"""Observable ledger behavior through its command line."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "adoption-triage/scripts/ledger.py"


class AdoptionLedgerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.events = Path(self.temp.name) / "events.jsonl"
        self.imports = Path(self.temp.name) / "imports"
        self.writer_config = Path(self.temp.name) / "writer.json"
        self.writer_config.write_text('{"decision_writer": true, "name": "board"}')

    def run_ledger(self, command: list[str], body: dict | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(SCRIPT), "--events", str(self.events),
                               "--imports", str(self.imports), "--decision-config", str(self.writer_config),
                               *command],
                              input=json.dumps(body, ensure_ascii=False) if body is not None else None,
                              text=True, capture_output=True)

    def proposal(self, proposal_id: str | None = None, *, target: str | None = None) -> str:
        result = self.run_ledger(["propose"], {
            **({"proposal_id": proposal_id} if proposal_id else {}),
            "source": {"session": "triage", "worktree": "triage"},
            "fact": "同じ失敗が続いた", "proposal": "設定を直す", "reason": "使い方に関わる",
            "recommendation": "adopt", "priority": "high", "evidence": ["2026-10-26 17:00"], "target": target})
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)["proposal_id"]

    def test_decisions_are_appended_and_dates_survive_revoke(self) -> None:
        proposal_id = self.proposal()
        for decision in ("hold", "adopt", "revoke"):
            result = self.run_ledger(["decide"], {"proposal_id": proposal_id,
                                     "decision": decision, "actor": "Eotel"})
            self.assertEqual(result.returncode, 0, result.stderr)
            if decision == "adopt":
                adopted_id = json.loads(result.stdout)["id"]
                result = self.run_ledger(["record"], {"proposal_id": proposal_id,
                    "decision_id": adopted_id,
                    "outcome": "applied", "actor": "night worker", "result": "commit abc",
                    "undo": "revert commit abc"})
                self.assertEqual(result.returncode, 0, result.stderr)
            if decision == "revoke":
                revoked_id = json.loads(result.stdout)["id"]
        result = self.run_ledger(["record"], {"proposal_id": proposal_id,
            "decision_id": revoked_id,
            "outcome": "reverted", "actor": "night worker", "result": "reverted commit abc"})
        self.assertEqual(result.returncode, 0, result.stderr)
        view = self.run_ledger(["list", "--json"])
        self.assertEqual(view.returncode, 0, view.stderr)
        item = json.loads(view.stdout)["items"][0]
        self.assertEqual(item["status"], "revoked")
        self.assertIsNotNone(item["adopted_at"])
        self.assertIsNotNone(item["revoked_at"])
        self.assertIsNotNone(item["implemented_at"])
        self.assertIsNotNone(item["reverted_at"])
        self.assertEqual(len(item["decisions"]), 3)
        self.assertEqual(len(item["executions"]), 2)
        self.assertEqual(len(self.events.read_text().splitlines()), 6)

    def test_effect_review_follows_the_implemented_adoption(self) -> None:
        plan = {"after_days": 7, "metric": "Repeat failures per run", "comparison": "Comparable passing runs"}
        proposed = self.run_ledger(["propose"], {
            "source": {"session": "fixture", "worktree": "fixture"}, "fact": "Retries",
            "proposal": "Clarify the input", "reason": "Reduce retries", "recommendation": "adopt",
            "priority": "normal", "effect_plan": plan})
        self.assertEqual(proposed.returncode, 0, proposed.stderr)
        proposal_id = json.loads(proposed.stdout)["proposal_id"]
        decision = {"proposal_id": proposal_id, "decision": "adopt", "actor": "board"}
        adopted = self.run_ledger(["decide"], decision)
        self.assertEqual(adopted.returncode, 0, adopted.stderr)
        adoption_id = json.loads(adopted.stdout)["id"]

        def due(day: str) -> list[dict]:
            response = self.run_ledger(["effect-due", "--as-of", day])
            self.assertEqual(response.returncode, 0, response.stderr)
            return json.loads(response.stdout)["items"]

        self.assertEqual(due("2028-01-01"), [])
        execution = {"proposal_id": proposal_id, "decision_id": adoption_id, "outcome": "applied",
                     "actor": "worker", "result": "commit abc"}
        implementation = self.run_ledger(["record"], execution)
        self.assertEqual(implementation.returncode, 0, implementation.stderr)
        rows = [json.loads(line) for line in self.events.read_text().splitlines()]
        for row, stamp in zip(rows, ("2026-12-01T12:00:00Z", "2026-12-02T12:00:00Z",
                                     "2027-01-10T16:00:00Z"), strict=True):
            row["ts"] = stamp
        self.events.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertEqual(due("2027-01-17"), [])
        item, = due("2027-01-18")
        self.assertEqual((item["proposal_id"], item["decision_id"], item["effect_plan"]), (proposal_id, adoption_id, plan))
        self.assertEqual(item["review_on"], "2027-01-18")

        review = {"proposal_id": proposal_id, "decision_id": adoption_id, "effect": "inconclusive",
                  "basis": "Only one comparable run", "observed_from": "2027-01-11",
                  "observed_to": "2027-01-18", "observations": 1}
        self.assertEqual(self.run_ledger(["record-effect"], review).returncode, 1)
        invalid = self.run_ledger(["record-effect"], {**review, "observations": True, "next_review_on": "2027-01-25"})
        self.assertEqual(invalid.returncode, 1, invalid.stderr)
        saved = self.run_ledger(["record-effect"], {**review, "next_review_on": "2027-01-25"})
        self.assertEqual(saved.returncode, 0, saved.stderr)
        self.assertEqual(due("2027-01-24"), [])
        self.assertEqual(due("2027-01-25")[0]["review_on"], "2027-01-25")
        closed = self.run_ledger(["record-effect"], {**review, "observed_to": "2027-01-25",
                                                   "close_reason": "The component was retired"})
        self.assertEqual(closed.returncode, 0, closed.stderr)
        self.assertEqual(due("2027-02-01"), [])
        item, = json.loads(self.run_ledger(["list", "--json"]).stdout)["items"]
        self.assertEqual(item["status"], "adopted")
        self.assertEqual(item["current_execution"]["outcome"], "applied")
        self.assertEqual(item["effect_reviews"], [json.loads(saved.stdout), json.loads(closed.stdout)])
        self.assertEqual(item["supporting_events"], [])

        revoked = self.run_ledger(["decide"], {**decision, "decision": "revoke"})
        self.assertEqual(revoked.returncode, 0, revoked.stderr)
        valid_events = self.events.read_text()
        invalid_review = {**json.loads(saved.stdout), "id": str(uuid.uuid4()), "decision_id": json.loads(revoked.stdout)["id"]}
        self.events.write_text(valid_events + json.dumps(invalid_review) + "\n")
        invalid_replay = self.run_ledger(["list", "--json"])
        self.assertNotEqual(invalid_replay.returncode, 0)
        self.assertIn("effect review without a planned adoption", invalid_replay.stderr)
        self.events.write_text(valid_events)
        readopted = self.run_ledger(["decide"], decision)
        self.assertEqual(readopted.returncode, 0, readopted.stderr)
        self.assertEqual(self.run_ledger(["record-effect"], {**review, "next_review_on": "2027-01-25"}).returncode, 1)
        applied = self.run_ledger(["record"], {**execution, "decision_id": json.loads(readopted.stdout)["id"]})
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual(len(due("2028-01-01")), 1)

    def test_expected_adoption_id_protects_a_newer_adoption_across_cli_processes(self) -> None:
        proposal_id = self.proposal(str(uuid.uuid4()).upper())
        body = {"proposal_id": proposal_id, "actor": "Eotel"}
        first = self.run_ledger(["decide"], {**body, "decision": "adopt"})
        self.assertEqual(first.returncode, 0, first.stderr)
        first_id = json.loads(first.stdout)["id"]
        for decision in ("revoke", "adopt"):
            latest = self.run_ledger(["decide"], {**body, "decision": decision})
            self.assertEqual(latest.returncode, 0, latest.stderr)
        latest_id = json.loads(latest.stdout)["id"]
        before = self.events.read_bytes()

        stale = self.run_ledger(["decide", "--expected-adoption-id", first_id], {**body, "decision": "hold"})
        self.assertIn("expected adoption is no longer current", stale.stderr)
        self.assertEqual(self.events.read_bytes(), before)

        changed = self.run_ledger(["decide", "--expected-adoption-id", latest_id], {**body, "decision": "hold"})
        self.assertEqual(changed.returncode, 0, changed.stderr)
        self.assertTrue(json.loads(changed.stdout)["revoked"])
        item, = json.loads(self.run_ledger(["list", "--json"]).stdout)["items"]
        self.assertEqual(item["status"], "held")
        revoke, hold = item["decisions"][-2:]
        self.assertEqual([revoke["decision"], hold["decision"]], ["revoke", "hold"])
        self.assertEqual(revoke["after_id"], latest_id)
        self.assertEqual(hold["after_id"], revoke["id"])

    def test_invalid_transition_does_not_append(self) -> None:
        proposal_id = self.proposal()
        result = self.run_ledger(["decide"], {"proposal_id": proposal_id,
                                 "decision": "revoke", "actor": "Eotel"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.events.read_text().splitlines()), 1)

    def test_only_configured_writer_can_decide(self) -> None:
        proposal_id = self.proposal()
        self.writer_config.write_text('{"decision_writer": false}')
        result = self.run_ledger(["decide"], {"proposal_id": proposal_id,
            "decision": "adopt", "actor": "other Mac"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.events.read_text().splitlines()), 1)

    def test_support_adds_evidence_without_creating_another_proposal(self) -> None:
        proposal_id = self.proposal()
        result = self.run_ledger(["support"], {"proposal_id": proposal_id,
            "source": {"session": "next triage", "worktree": "triage"},
            "evidence": ["2026-10-26 18:10 に再発"]})
        self.assertEqual(result.returncode, 0, result.stderr)
        view = self.run_ledger(["list", "--json"])
        items = json.loads(view.stdout)["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["evidence"], ["2026-10-26 17:00", "2026-10-26 18:10 に再発"])
        self.assertEqual(items[0]["supporting_events"][0]["source"]["session"], "next triage")

    def test_readoption_needs_a_new_execution(self) -> None:
        proposal_id = self.proposal()
        for decision in ("adopt", "revoke", "adopt"):
            result = self.run_ledger(["decide"], {"proposal_id": proposal_id,
                                     "decision": decision, "actor": "Eotel"})
            self.assertEqual(result.returncode, 0, result.stderr)
            if decision == "adopt" and len(self.events.read_text().splitlines()) == 2:
                applied = self.run_ledger(["record"], {"proposal_id": proposal_id,
                    "decision_id": json.loads(result.stdout)["id"],
                    "outcome": "applied", "actor": "worker", "result": "commit abc"})
                self.assertEqual(applied.returncode, 0, applied.stderr)
        item = json.loads(self.run_ledger(["list", "--json"]).stdout)["items"][0]
        self.assertEqual(item["status"], "adopted")
        self.assertIsNone(item["implemented_at"])
        self.assertIsNone(item["revoked_at"])

    def test_failed_execution_does_not_describe_a_later_decision(self) -> None:
        proposal_id = self.proposal()
        adopted = self.run_ledger(["decide"], {"proposal_id": proposal_id,
            "decision": "adopt", "actor": "Eotel"})
        self.assertEqual(adopted.returncode, 0, adopted.stderr)
        failed = self.run_ledger(["record"], {"proposal_id": proposal_id,
            "decision_id": json.loads(adopted.stdout)["id"],
            "outcome": "failed", "actor": "worker", "result": "適用に失敗"})
        self.assertEqual(failed.returncode, 0, failed.stderr)
        item = json.loads(self.run_ledger(["list", "--json"]).stdout)["items"][0]
        self.assertEqual(item["current_execution"]["result"], "適用に失敗")
        revoked = self.run_ledger(["decide"], {"proposal_id": proposal_id,
            "decision": "revoke", "actor": "Eotel"})
        self.assertEqual(revoked.returncode, 0, revoked.stderr)
        item = json.loads(self.run_ledger(["list", "--json"]).stdout)["items"][0]
        self.assertEqual(item["status"], "revoked")
        self.assertIsNone(item["current_execution"])
        reversal_failed = self.run_ledger(["record"], {"proposal_id": proposal_id,
            "decision_id": json.loads(revoked.stdout)["id"],
            "outcome": "failed", "actor": "worker", "result": "取り消しに失敗"})
        self.assertEqual(reversal_failed.returncode, 0, reversal_failed.stderr)
        item = json.loads(self.run_ledger(["list", "--json"]).stdout)["items"][0]
        self.assertEqual(item["current_execution"]["result"], "取り消しに失敗")

    def test_late_reversal_stays_with_its_decision(self) -> None:
        proposal_id = self.proposal()
        adopted = self.run_ledger(["decide"], {"proposal_id": proposal_id,
            "decision": "adopt", "actor": "Eotel"})
        self.assertEqual(adopted.returncode, 0, adopted.stderr)
        revoked = self.run_ledger(["decide"], {"proposal_id": proposal_id,
            "decision": "revoke", "actor": "Eotel"})
        self.assertEqual(revoked.returncode, 0, revoked.stderr)
        readopted = self.run_ledger(["decide"], {"proposal_id": proposal_id,
            "decision": "adopt", "actor": "Eotel"})
        self.assertEqual(readopted.returncode, 0, readopted.stderr)
        missing_id = self.run_ledger(["record"], {"proposal_id": proposal_id,
            "outcome": "failed", "actor": "worker", "result": "失敗"})
        self.assertNotEqual(missing_id.returncode, 0)
        revoked_id = json.loads(revoked.stdout)["id"]
        for outcome, result in (("reverted", "旧変更を取り消した"), ("failed", "旧取り消しの報告に失敗")):
            recorded = self.run_ledger(["record"], {"proposal_id": proposal_id,
                "decision_id": revoked_id, "outcome": outcome, "actor": "worker", "result": result})
            self.assertEqual(recorded.returncode, 0, recorded.stderr)
        item = json.loads(self.run_ledger(["list", "--json"]).stdout)["items"][0]
        self.assertEqual(item["status"], "adopted")
        self.assertIsNone(item["current_execution"])
        self.assertIsNone(item["reverted_at"])
        self.assertEqual([event["decision_id"] for event in item["executions"]], [revoked_id, revoked_id])

    def test_clock_ahead_decision_precedes_remote_execution(self) -> None:
        proposal_id = self.proposal()
        decision = self.run_ledger(["decide"], {"proposal_id": proposal_id,
            "decision": "adopt", "actor": "Eotel"})
        self.assertEqual(decision.returncode, 0, decision.stderr)
        applied = self.run_ledger(["record"], {"proposal_id": proposal_id,
            "decision_id": json.loads(decision.stdout)["id"],
            "outcome": "applied", "actor": "worker", "result": "commit abc"})
        self.assertEqual(applied.returncode, 0, applied.stderr)
        rows = [json.loads(line) for line in self.events.read_text().splitlines()]
        rows[1]["ts"] = "2026-10-26T23:00:00+09:00"
        self.events.write_text("".join(json.dumps(row) + "\n" for row in rows[:2]))
        self.imports.mkdir()
        (self.imports / "remote.jsonl").write_text(json.dumps(rows[2]) + "\n")
        view = self.run_ledger(["list", "--json"])
        self.assertEqual(view.returncode, 0, view.stderr)
        self.assertEqual(json.loads(view.stdout)["items"][0]["status"], "adopted")
        self.assertEqual(len(json.loads(view.stdout)["items"][0]["executions"]), 1)

    def consolidation(self, relation: str, targets: list[str]) -> subprocess.CompletedProcess[str]:
        return self.run_ledger(["propose"], {
            "source": {"session": "adoption-consolidate", "worktree": "adoption-consolidate"},
            "fact": "同じ話題の案が別々に届いた", "proposal": "検査の option にまとめる",
            "reason": "道具で守らせる", "recommendation": "adopt", "priority": "normal",
            "evidence": ["ledger.py:1"], relation: targets})

    def test_consolidation_links_merged_and_retired_proposals(self) -> None:
        first, second, stale = self.proposal(), self.proposal(), self.proposal()
        merged = self.consolidation("merges", [first, second])
        self.assertEqual(merged.returncode, 0, merged.stderr)
        retired = self.consolidation("retires", [stale])
        self.assertEqual(retired.returncode, 0, retired.stderr)
        items = {item["proposal_id"]: item for item in
                 json.loads(self.run_ledger(["list", "--json"]).stdout)["items"]}
        merged_id = json.loads(merged.stdout)["proposal_id"]
        retired_id = json.loads(retired.stdout)["proposal_id"]
        self.assertEqual(items[merged_id]["merges"], [first, second])
        self.assertEqual(items[retired_id]["retires"], [stale])
        self.assertEqual(items[first]["merged_into"], [merged_id])
        self.assertEqual(items[second]["merged_into"], [merged_id])
        self.assertEqual(items[stale]["retired_by"], [retired_id])
        self.assertEqual(items[stale]["merged_into"], [])

    def test_consolidation_needs_open_targets_not_already_consolidated(self) -> None:
        target, closed = self.proposal(), self.proposal()
        self.run_ledger(["decide"], {"proposal_id": closed, "decision": "reject", "actor": "Eotel"})
        first = self.consolidation("merges", [target])
        self.assertEqual(first.returncode, 0, first.stderr)
        first_id = json.loads(first.stdout)["proposal_id"]
        candidates = json.loads(self.run_ledger(["list", "--json", "--candidates"]).stdout)["items"]
        self.assertEqual([item["proposal_id"] for item in candidates], [first_id])
        lines = len(self.events.read_text().splitlines())
        for relation, targets in (("retires", [target]), ("merges", [closed]),
                                  ("merges", [str(uuid.uuid4())])):
            with self.subTest(relation=relation, targets=targets):
                result = self.consolidation(relation, targets)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(len(self.events.read_text().splitlines()), lines)
        self.run_ledger(["decide"], {"proposal_id": first_id, "decision": "reject", "actor": "Eotel"})
        candidates = json.loads(self.run_ledger(["list", "--json", "--candidates"]).stdout)["items"]
        self.assertEqual([item["proposal_id"] for item in candidates], [target])
        again = self.consolidation("retires", [target])
        self.assertEqual(again.returncode, 0, again.stderr)
        lines = len(self.events.read_text().splitlines())
        for decision in ("adopt", "hold"):
            with self.subTest(reactivated=decision):
                result = self.run_ledger(["decide"], {"proposal_id": first_id, "decision": decision,
                                                      "actor": "Eotel"})
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(len(self.events.read_text().splitlines()), lines)

    def test_adopting_a_consolidation_closes_its_open_targets(self) -> None:
        pending, held, adopted, stale = (self.proposal() for _ in range(4))
        for target, decision in ((held, "hold"), (adopted, "adopt")):
            self.run_ledger(["decide"], {"proposal_id": target, "decision": decision, "actor": "Eotel"})
        merged = json.loads(self.consolidation("merges", [pending, held]).stdout)["proposal_id"]
        retired = json.loads(self.consolidation("retires", [stale, adopted]).stdout)["proposal_id"]

        def statuses() -> dict[str, str]:
            return {item["proposal_id"]: item["status"]
                    for item in json.loads(self.run_ledger(["list", "--json"]).stdout)["items"]}

        for owner, decision in ((merged, "hold"), (retired, "reject")):
            self.run_ledger(["decide"], {"proposal_id": owner, "decision": decision, "actor": "Eotel"})
        self.assertEqual([statuses()[key] for key in (pending, held, adopted, stale)],
                         ["pending", "held", "adopted", "pending"])
        result = self.run_ledger(["decide"], {"proposal_id": merged, "decision": "adopt", "actor": "Eotel"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({row["proposal_id"]: row["decision"] for row in json.loads(result.stdout)["closed"]},
                         {pending: "reject", held: "reject"})
        result = self.run_ledger(["decide"], {"proposal_id": retired, "decision": "adopt", "actor": "Eotel"})
        self.assertEqual({row["proposal_id"]: row["decision"] for row in json.loads(result.stdout)["closed"]},
                         {stale: "reject", adopted: "revoke"})
        self.assertEqual([statuses()[key] for key in (pending, held, adopted, stale)],
                         ["rejected", "rejected", "revoked", "rejected"])
        items = {item["proposal_id"]: item for item in
                 json.loads(self.run_ledger(["list", "--json"]).stdout)["items"]}
        self.assertTrue(items[pending]["decisions"][-1]["reason"].startswith("統合先"))
        self.assertTrue(items[stale]["decisions"][-1]["reason"].startswith("取り下げの提案"))
        reopened = self.run_ledger(["decide"], {"proposal_id": pending, "decision": "adopt", "actor": "Eotel"})
        self.assertEqual(reopened.returncode, 0, reopened.stderr)

    def test_adopting_a_later_consolidation_closes_the_earlier_ones_targets(self) -> None:
        original = self.proposal()
        first = json.loads(self.consolidation("merges", [original]).stdout)["proposal_id"]
        second = json.loads(self.consolidation("merges", [first]).stdout)["proposal_id"]
        result = self.run_ledger(["decide"], {"proposal_id": second, "decision": "adopt", "actor": "Eotel"})
        self.assertEqual({row["proposal_id"] for row in json.loads(result.stdout)["closed"]}, {first, original})
        candidates = json.loads(self.run_ledger(["list", "--json", "--candidates"]).stdout)["items"]
        self.assertNotIn(original, [item["proposal_id"] for item in candidates])

    def items(self) -> dict[str, dict]:
        return {item["proposal_id"]: item for item in json.loads(self.run_ledger(["list", "--json"]).stdout)["items"]}

    def candidates(self) -> list[str]:
        return [item["proposal_id"] for item in
                json.loads(self.run_ledger(["list", "--json", "--candidates"]).stdout)["items"]]

    def test_an_adopted_retirement_is_done_and_leaves_the_candidates(self) -> None:
        stale = self.proposal()
        retired = json.loads(self.consolidation("retires", [stale]).stdout)["proposal_id"]
        decided = json.loads(self.run_ledger(["decide"], {"proposal_id": retired, "decision": "adopt",
                                                          "actor": "Eotel"}).stdout)
        self.assertEqual(self.items()[retired]["implemented_at"], decided["ts"])
        self.assertEqual(self.candidates(), [])

    def test_merges_refuse_an_adopted_proposal(self) -> None:
        adopted = self.proposal()
        self.run_ledger(["decide"], {"proposal_id": adopted, "decision": "adopt", "actor": "Eotel"})
        lines = len(self.events.read_text().splitlines())
        result = self.consolidation("merges", [adopted])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("retires", result.stderr)
        self.assertIn("confirms", result.stderr)
        self.assertEqual(len(self.events.read_text().splitlines()), lines)

    def test_adopting_a_confirmation_records_the_work_as_applied(self) -> None:
        done, pending = self.proposal(), self.proposal()
        adoption = json.loads(self.run_ledger(["decide"], {"proposal_id": done, "decision": "adopt",
                                                           "actor": "Eotel"}).stdout)
        self.assertNotEqual(self.consolidation("confirms", [pending]).returncode, 0)
        confirmed = self.consolidation("confirms", [done])
        self.assertEqual(confirmed.returncode, 0, confirmed.stderr)
        confirmation = json.loads(confirmed.stdout)["proposal_id"]
        self.assertEqual(self.items()[done]["confirmed_by"], [confirmation])
        self.assertEqual(sorted(self.candidates()), sorted([pending, confirmation]))
        result = self.run_ledger(["decide"], {"proposal_id": confirmation, "decision": "adopt", "actor": "Eotel"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["closed"], [])
        items = self.items()
        self.assertEqual(items[done]["status"], "adopted")
        execution = items[done]["current_execution"]
        self.assertEqual((execution["outcome"], execution["decision_id"], execution["actor"], execution["result"]),
                         ("applied", adoption["id"], "Eotel", "実施の確認「検査の option にまとめる」を採用"))
        self.assertIsNotNone(items[done]["implemented_at"])
        self.assertIsNotNone(items[confirmation]["implemented_at"])
        self.assertEqual(self.candidates(), [pending])

    def test_owner_names_the_lane_its_brief_and_whether_the_work_is_done(self) -> None:
        proposal_id = self.proposal()
        adoption = json.loads(self.run_ledger(["decide"], {"proposal_id": proposal_id, "decision": "adopt",
                                                           "actor": "Eotel"}).stdout)["id"]

        def record(outcome: str, actor: str, result: str, decision_id: str = adoption) -> None:
            recorded = self.run_ledger(["record"], {"proposal_id": proposal_id, "decision_id": decision_id,
                                                    "outcome": outcome, "actor": actor, "result": result})
            self.assertEqual(recorded.returncode, 0, recorded.stderr)

        def owner() -> list[str]:
            shown = self.run_ledger(["owner", proposal_id[:8]])
            self.assertEqual(shown.returncode, 0, shown.stderr)
            return shown.stdout.rstrip("\n").split("\t")

        # The retrospective worker's handed_off only says the proposal waits for a lane.
        record("handed_off", "triage-retro", "worker は skill に書かず、担当へ渡した。")
        self.assertEqual(owner(), [proposal_id, "adopted", "担当 なし", "指示書 なし", "実施 未"])
        record("handed_off", "adopt-lane", "担当の handle term_1・指示書 /briefs/brief-1.md")
        self.assertEqual(owner(), [proposal_id, "adopted", "担当 adopt-lane", "指示書 /briefs/brief-1.md", "実施 未"])
        # The brief is the current lane's: one handed over without a brief has none, not the previous lane's.
        record("handed_off", "next-lane", "担当が手で記録した")
        self.assertEqual(owner(), [proposal_id, "adopted", "担当 next-lane", "指示書 なし", "実施 未"])
        record("applied", "next-lane", "報告 r1: PR #1 を merge")
        done = owner()
        self.assertEqual(done[:4], [proposal_id, "adopted", "担当 next-lane", "指示書 なし"])
        self.assertRegex(done[4], r"^実施 済 \d{4}-\d\d-\d\dT\d\d:\d\d$")
        record("failed", "triage-retro", "target skill is missing")
        self.assertEqual(owner()[4], done[4])
        held = self.run_ledger(["decide", "--expected-adoption-id", adoption], {
            "proposal_id": proposal_id, "decision": "hold", "actor": "Eotel"})
        self.assertEqual(held.returncode, 0, held.stderr)
        revoke_id = json.loads(held.stdout)["after_id"]
        record("failed", "triage-retro", "target skill is missing", revoke_id)
        self.assertRegex(owner()[4], r"^実施 失敗 \d{4}-\d\d-\d\dT\d\d:\d\d$")
        record("reverted", "triage-retro", "removed adopted line", revoke_id)
        self.assertRegex(owner()[4], r"^実施 戻した \d{4}-\d\d-\d\dT\d\d:\d\d$")
        unknown = self.run_ledger(["owner", "00000000"])
        self.assertEqual((unknown.returncode, unknown.stdout), (1, ""))
        self.assertIn("00000000", unknown.stderr)

    def test_tool_fix_ignores_document_appends_when_reporting_implementation(self) -> None:
        proposal_id = self.proposal(target="triage-retro:skill:sample:script（sample.py）")
        adopted = self.run_ledger(["decide"], {"proposal_id": proposal_id, "decision": "adopt", "actor": "Eotel"})
        self.assertEqual(adopted.returncode, 0, adopted.stderr)
        adoption = json.loads(adopted.stdout)["id"]

        def record(outcome: str, actor: str, result: str) -> dict:
            recorded = self.run_ledger(["record"], {"proposal_id": proposal_id, "decision_id": adoption,
                                                    "outcome": outcome, "actor": actor, "result": result})
            self.assertEqual(recorded.returncode, 0, recorded.stderr)
            return json.loads(recorded.stdout)

        def views() -> tuple[dict, dict]:
            before = self.events.read_bytes()
            listed = self.run_ledger(["list", "--json"])
            owned = self.run_ledger(["owner", "--json", proposal_id])
            self.assertEqual((listed.returncode, owned.returncode), (0, 0), listed.stderr + owned.stderr)
            self.assertEqual(self.events.read_bytes(), before)
            return json.loads(listed.stdout)["items"][0], json.loads(owned.stdout)["items"][0]

        document = record("applied", "triage-retro", "appended to sample/references/observed-triage-facts.md")
        initial, owner = views()
        self.assertIsNone(initial["implemented_at"])
        self.assertIsNone(owner["owner"])
        self.assertEqual(owner["state"], "未")

        record("handed_off", "sample-lane", "担当の handle term_1・指示書 /briefs/brief-1.md")
        handed_off, owner = views()
        self.assertIsNone(handed_off["implemented_at"])
        self.assertEqual((owner["owner"], owner["state"]), ("sample-lane", "未"))

        applied = record("applied", "sample-lane", "commit abc")
        later_document = record("applied", "triage-retro", document["result"])
        completed, owner = views()
        self.assertEqual(completed["implemented_at"], applied["ts"])
        self.assertEqual(completed["current_execution"], applied)
        self.assertEqual(completed["latest_event_id"], later_document["id"])
        self.assertEqual([row for row in completed["executions"] if row["outcome"] == "applied"],
                         [document, applied, later_document])
        self.assertEqual((owner["owner"], owner["state"]), ("sample-lane", f"済 {applied['ts'][:16]}"))

    def test_list_returns_only_the_proposals_named_by_id_prefix(self) -> None:
        first, _, third = self.proposal(), self.proposal(), self.proposal()
        shown = self.run_ledger(["list", "--json", "--id", f"{third[:8]},{first}"])
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertEqual([item["proposal_id"] for item in json.loads(shown.stdout)["items"]], [third, first])
        unknown = self.run_ledger(["list", "--id", "00000000"])
        self.assertEqual((unknown.returncode, unknown.stdout), (1, ""))
        self.assertIn("00000000", unknown.stderr)

    def test_closing_a_consolidation_keeps_its_adopted_targets_adopted(self) -> None:
        adopted, pending = self.proposal(), self.proposal()
        merged = json.loads(self.consolidation("merges", [adopted, pending]).stdout)["proposal_id"]
        # Before merges refused adopted targets, a consolidation could take one already adopted.
        self.run_ledger(["decide"], {"proposal_id": adopted, "decision": "adopt", "actor": "Eotel"})
        retired = json.loads(self.consolidation("retires", [merged]).stdout)["proposal_id"]
        result = self.run_ledger(["decide"], {"proposal_id": retired, "decision": "adopt", "actor": "Eotel"})
        self.assertEqual({row["proposal_id"]: row["decision"] for row in json.loads(result.stdout)["closed"]},
                         {merged: "reject", pending: "reject"})
        self.assertEqual(self.items()[adopted]["status"], "adopted")

    def test_empty_proposal_id_does_not_append(self) -> None:
        result = self.run_ledger(["propose"], {
            "proposal_id": "", "source": {"session": "triage", "worktree": "triage"},
            "fact": "失敗", "proposal": "設定を直す", "reason": "繰り返す",
            "recommendation": "adopt", "priority": "high"})
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.events.exists())

    def test_invalid_jsonl_field_types_fail_before_projection(self) -> None:
        self.proposal()
        original = self.events.read_bytes()
        event = json.loads(original)
        for field, value in (("ts", 42), ("evidence", [42]), ("target", []), ("source", None)):
            with self.subTest(field=field):
                corrupted = {**event, field: value}
                self.events.write_text(json.dumps(corrupted) + "\n")
                result = self.run_ledger(["list", "--json"])
                self.assertEqual(result.returncode, 1)
                self.assertIn("invalid event", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.events.read_text(), json.dumps(corrupted) + "\n")
        self.events.write_bytes(original)

    def test_imports_are_read_without_changing_local_log(self) -> None:
        self.imports.mkdir()
        remote = self.imports / "other-mac.jsonl"
        result = self.run_ledger(["propose"], {
            "source": {"session": "remote", "worktree": "triage"},
            "fact": "遠回り", "proposal": "手順を足す", "reason": "影響の確認が必要",
            "recommendation": "adopt", "priority": "normal", "evidence": []})
        self.assertEqual(result.returncode, 0, result.stderr)
        remote.write_bytes(self.events.read_bytes())
        self.events.unlink()
        view = self.run_ledger(["list", "--json"])
        self.assertEqual(len(json.loads(view.stdout)["items"]), 1)
        self.assertFalse(self.events.exists())

    def test_collect_keeps_remote_history_and_rejects_truncation(self) -> None:
        proposal_id = self.proposal()
        supported = self.run_ledger(["support"], {"proposal_id": proposal_id,
            "source": {"session": "remote", "worktree": "preview"},
            "evidence": ["別の記録"]})
        self.assertEqual(supported.returncode, 0, supported.stderr)
        remote = Path(self.temp.name) / "remote.jsonl"
        rows = [json.loads(line) for line in self.events.read_text().splitlines()]
        for row in rows:
            row["host"] = "renamed-os-host"
        remote.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
        self.events.unlink()
        bin_dir = Path(self.temp.name) / "bin"
        bin_dir.mkdir()
        scp = bin_dir / "scp"
        scp.write_text(f"#!{sys.executable}\nimport os, shutil, sys\nshutil.copyfile(os.environ['FAKE_REMOTE'], sys.argv[-1])\n")
        scp.chmod(0o755)
        config = Path(self.temp.name) / "hosts.json"
        config.write_text(json.dumps({"hosts": [{"name": "other-mac", "ssh_target": "remote",
                                                   "remote_path": "/remote/events.jsonl"}]}))
        command = [sys.executable, str(SCRIPT), "--events", str(self.events),
                   "--imports", str(self.imports), "collect", "--config", str(config)]
        env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
               "FAKE_REMOTE": str(remote)}
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        view = self.run_ledger(["list", "--json"])
        self.assertEqual(json.loads(view.stdout)["items"][0]["proposal_id"], proposal_id)
        remote.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in reversed(rows)))
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([json.loads(line)["type"] for line in (self.imports / "other-mac.jsonl").read_text().splitlines()],
                         ["proposal", "evidence"])
        decision = {**rows[1], "type": "decision", "decision": "adopt", "actor": "other Mac"}
        remote.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in [rows[0], decision]))
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        remote.write_text("")
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(proposal_id, (self.imports / "other-mac.jsonl").read_text())

    def test_remote_implementer_reads_writer_decision_before_recording(self) -> None:
        root = Path(self.temp.name)
        writer = root / "writer"
        remote = root / "remote"
        writer.mkdir()
        remote.mkdir()
        writer_config = writer / "hosts.json"
        remote_config = remote / "hosts.json"
        writer_config.write_text(json.dumps({"decision_writer": True, "name": "board", "hosts": [{
            "name": "remote", "ssh_target": "remote", "remote_path": "/remote/events.jsonl"}]}))
        remote_config.write_text(json.dumps({"trusted_writer": "board", "hosts": []}))
        bin_dir = root / "bin"
        bin_dir.mkdir()
        scp = bin_dir / "scp"
        scp.write_text(f"#!{sys.executable}\nimport json, os, shutil, sys\n"
                       "files = json.loads(os.environ['FAKE_FILES'])\n"
                       "shutil.copyfile(files[sys.argv[-2].split(':', 1)[0]], sys.argv[-1])\n")
        scp.chmod(0o755)
        ssh = bin_dir / "ssh"
        ssh.write_text(f"#!{sys.executable}\nimport os, subprocess, sys\n"
                       "command = [sys.executable, os.environ['FAKE_SCRIPT'], '--events', os.environ['FAKE_REMOTE_EVENTS'], "
                       "'--imports', os.environ['FAKE_REMOTE_IMPORTS'], 'receive', '--name', 'board', "
                       "'--config', os.environ['FAKE_REMOTE_CONFIG']]\n"
                       "result = subprocess.run(command, input=sys.stdin.buffer.read(), capture_output=True)\n"
                       "sys.stdout.buffer.write(result.stdout); sys.stderr.buffer.write(result.stderr)\n"
                       "sys.exit(result.returncode)\n")
        ssh.chmod(0o755)
        env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
               "FAKE_FILES": json.dumps({"remote": str(remote / "events.jsonl"),
                                          "writer": str(writer / "events.jsonl")}),
               "FAKE_SCRIPT": str(SCRIPT), "FAKE_REMOTE_EVENTS": str(remote / "events.jsonl"),
               "FAKE_REMOTE_IMPORTS": str(remote / "imports"), "FAKE_REMOTE_CONFIG": str(remote_config)}

        def run(directory: Path, config: Path, command: list[str], body: dict | None = None) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, str(SCRIPT), "--events", str(directory / "events.jsonl"),
                                   "--imports", str(directory / "imports"), "--decision-config", str(config),
                                   *command], input=json.dumps(body) if body is not None else None,
                                  env=env, text=True, capture_output=True)

        proposed = run(remote, remote_config, ["propose"], {
            "source": {"session": "remote", "worktree": "remote"}, "fact": "遠隔で失敗した",
            "proposal": "手順を直す", "reason": "使い方に関わる", "recommendation": "adopt",
            "priority": "normal"})
        self.assertEqual(proposed.returncode, 0, proposed.stderr)
        proposal_id = json.loads(proposed.stdout)["proposal_id"]
        collected = run(writer, writer_config, ["collect", "--config", str(writer_config)])
        self.assertEqual(collected.returncode, 0, collected.stderr)
        proposed_row = json.loads((remote / "events.jsonl").read_text().strip())
        other_evidence = {"id": str(uuid.uuid4()), "ts": proposed_row["ts"], "host": "other Mac",
                          "type": "evidence", "proposal_id": proposal_id, "after_id": proposed_row["id"],
                          "source": {"session": "other", "worktree": "other"}, "evidence": ["別の Mac でも再発"]}
        (writer / "imports" / "other.jsonl").write_text(json.dumps(other_evidence, ensure_ascii=False) + "\n")
        adopted = run(writer, writer_config, ["decide"], {"proposal_id": proposal_id,
            "decision": "adopt", "actor": "Eotel"})
        self.assertEqual(adopted.returncode, 0, adopted.stderr)
        adopted_id = json.loads(adopted.stdout)["id"]
        before_sync = run(remote, remote_config, ["record"], {"proposal_id": proposal_id,
            "decision_id": adopted_id,
            "outcome": "applied", "actor": "remote worker", "result": "commit abc"})
        self.assertNotEqual(before_sync.returncode, 0)
        synchronized = run(writer, writer_config, ["collect", "--config", str(writer_config)])
        self.assertEqual(synchronized.returncode, 0, synchronized.stderr)
        applied = run(remote, remote_config, ["record"], {"proposal_id": proposal_id,
            "decision_id": adopted_id,
            "outcome": "applied", "actor": "remote worker", "result": "commit abc"})
        self.assertEqual(applied.returncode, 0, applied.stderr)
        collected = run(writer, writer_config, ["collect", "--config", str(writer_config)])
        self.assertEqual(collected.returncode, 0, collected.stderr)
        view = run(writer, writer_config, ["list", "--json"])
        self.assertEqual(view.returncode, 0, view.stderr)
        item = json.loads(view.stdout)["items"][0]
        self.assertEqual(item["status"], "adopted")
        self.assertEqual(item["executions"][0]["result"], "commit abc")
        revoked = run(writer, writer_config, ["decide"], {"proposal_id": proposal_id,
            "decision": "revoke", "actor": "Eotel"})
        self.assertEqual(revoked.returncode, 0, revoked.stderr)
        late_result = run(remote, remote_config, ["record"], {"proposal_id": proposal_id,
            "decision_id": adopted_id,
            "outcome": "applied", "actor": "remote worker", "result": "late commit"})
        self.assertEqual(late_result.returncode, 0, late_result.stderr)
        collected = run(writer, writer_config, ["collect", "--config", str(writer_config)])
        self.assertEqual(collected.returncode, 0, collected.stderr)
        view = run(writer, writer_config, ["list", "--json"])
        self.assertEqual(view.returncode, 0, view.stderr)
        item = json.loads(view.stdout)["items"][0]
        self.assertEqual(item["status"], "revoked")
        self.assertIsNone(item["current_execution"])
        self.assertEqual(item["executions"][-1]["result"], "late commit")
        self.assertEqual(item["executions"][-1]["decision_id"], adopted_id)

    def test_collect_does_not_treat_read_failure_as_missing(self) -> None:
        root = Path(self.temp.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        for name, code in (("scp", 7), ("ssh", 1)):
            command = bin_dir / name
            command.write_text(f"#!{sys.executable}\nimport sys\nsys.exit({code})\n")
            command.chmod(0o755)
        config = root / "hosts.json"
        config.write_text(json.dumps({"hosts": [{"name": "remote", "ssh_target": "remote",
            "remote_path": "/remote/events.jsonl"}]}))
        env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}
        command = [sys.executable, str(SCRIPT), "--events", str(self.events),
            "--imports", str(self.imports), "collect", "--config", str(config)]
        failed = subprocess.run(command, env=env, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("scp exit 7", failed.stderr)
        self.assertIn("remote check exit 1", failed.stderr)
        self.assertFalse((self.imports / "remote.jsonl").exists())
        missing = bin_dir / "ssh"
        missing.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(42)\n")
        empty = subprocess.run(command, env=env, capture_output=True, text=True)
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertEqual((self.imports / "remote.jsonl").read_bytes(), b"")

    def test_collect_on_a_ledger_copy_does_not_reach_the_configured_macs(self) -> None:
        root = Path(self.temp.name)
        home = root / "home"
        (home / ".config/adoption-triage").mkdir(parents=True)
        (home / ".config/adoption-triage/hosts.json").write_text(json.dumps({
            "decision_writer": True, "name": "board",
            "hosts": [{"name": "real-mac", "ssh_target": "real-mac", "remote_path": "/real/events.jsonl"}]}))
        self.proposal()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        calls = root / "calls.log"
        for name in ("scp", "ssh"):
            command = bin_dir / name
            command.write_text(f"#!{sys.executable}\nimport sys\n"
                               f"open({str(calls)!r}, 'a').write(' '.join(sys.argv) + '\\n')\nsys.exit(1)\n")
            command.chmod(0o755)
        env = {**os.environ, "HOME": str(home), "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}
        result = subprocess.run([sys.executable, str(SCRIPT), "--events", str(self.events),
                                 "--imports", str(self.imports), "collect"],
                                env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--config", result.stderr)
        self.assertFalse(calls.exists(), calls.read_text() if calls.exists() else "")

    def test_writer_snapshot_may_reorder_but_cannot_drop_history(self) -> None:
        config = Path(self.temp.name) / "remote-hosts.json"
        config.write_text(json.dumps({"trusted_writer": "board", "hosts": []}))
        rows = [{"id": str(uuid.uuid4()), "ts": "2026-10-26T19:00:00+09:00", "host": "writer",
                 "type": "proposal", "proposal_id": str(uuid.uuid4()),
                 "source": {"session": "writer", "worktree": "writer"}, "fact": "再発",
                 "proposal": f"案 {index}", "reason": "判断待ち", "recommendation": "adopt",
                 "priority": "normal", "evidence": []} for index in range(3)]

        def receive(snapshot: list[dict]) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, str(SCRIPT), "--events", str(self.events),
                "--imports", str(self.imports), "receive", "--name", "board", "--config", str(config)],
                input="".join(json.dumps(row) + "\n" for row in snapshot), text=True, capture_output=True)

        self.assertEqual(receive(rows[:2]).returncode, 0)
        reordered = receive([rows[1], rows[0], rows[2]])
        self.assertEqual(reordered.returncode, 0, reordered.stderr)
        view = self.run_ledger(["list", "--json"])
        self.assertEqual(len(json.loads(view.stdout)["items"]), 3)
        dropped = receive([rows[1], rows[2]])
        self.assertNotEqual(dropped.returncode, 0)
        self.assertEqual(len((self.imports / "board.jsonl").read_text().splitlines()), 3)


if __name__ == "__main__":
    unittest.main()
