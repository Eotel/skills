from datetime import date
import fcntl
import importlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
import uuid


SCRIPTS = Path(__file__).resolve().parents[1] / "adoption-triage/scripts"
sys.path.insert(0, str(SCRIPTS))
adoption_submit = importlib.import_module("adoption_submit")
ledger = importlib.import_module("ledger")


DAY = date(2026, 12, 1)


def candidate(provider: str, session: str, key: str = "release/deduplicate") -> dict:
    return {"provider": provider, "session": session, "key": key, "worktree": "release",
            "fact": "A repeated release created a second ticket.", "proposal": "Check for the existing ticket.",
            "reason": "The check prevents a second write.", "priority": "normal", "target": "release CLI",
            "failure": "Claude transcript L12", "resolution": "Codex rollout L43"}


class AdoptionSubmitTest(unittest.TestCase):
    def setUp(self) -> None:
        root = self.enterContext(TemporaryDirectory())
        self.path = Path(root)
        self.events = self.path / "events.jsonl"
        self.imports = self.path / "imports"
        self.outbox = self.path / "events.outbox.sqlite3"

    def run_submit(self, *args: str, stdin: str | None = None, code: int = 0) -> str:
        result = subprocess.run([sys.executable, str(SCRIPTS / "adoption_submit.py"), "--events", str(self.events),
                                 "--imports", str(self.imports), *args], input=stdin, text=True, capture_output=True)
        self.assertEqual(result.returncode, code, result.stderr)
        return result.stdout

    def save(self, data: dict, command: str, *, code: int = 0) -> dict:
        file = self.path / "proposal.json"
        file.write_text(json.dumps(data))
        return json.loads(self.run_submit(command, str(file), "--date", DAY.isoformat(), code=code))

    def stop(self, provider: str, session: str) -> None:
        raw = {"hook_event_name": "Stop", "session_id": session}
        if provider == "codex":
            raw["turn_id"] = "turn"
        self.assertEqual(self.run_submit("stop", "--provider", provider, stdin=json.dumps(raw)), "")

    def status(self) -> dict:
        return json.loads(self.run_submit("status", DAY.isoformat()))

    def test_direct_stop_recovery_share_the_remedy_and_session_scope(self) -> None:
        claude, codex = str(uuid.uuid4()), str(uuid.uuid4())
        self.stop("claude", claude)
        self.assertFalse(self.outbox.exists())
        plan = {"after_days": 7, "metric": "Duplicate tickets per release", "comparison": "Normal releases"}
        direct = self.save({**candidate("manual", "review"), "effect_plan": plan}, "submit")
        self.assertEqual(direct["status"], "registered")
        self.assertEqual(ledger.read_rows(self.events)[0]["effect_plan"], plan)
        self.save(candidate("claude", claude, "claude/repair"), "stage")
        self.save(candidate("codex", codex, "codex/repair"), "stage")
        self.stop("claude", claude)
        self.stop("claude", claude)
        self.assertEqual(len(ledger.read_rows(self.events)), 2)
        self.stop("codex", codex)
        self.assertEqual(self.save(candidate("codex", codex), "submit")["status"], "existing")
        self.assertEqual(json.loads(self.run_submit("recover")), [])
        self.assertEqual(len(ledger.read_rows(self.events)), 3)

    def test_reports_unknown_reviewed_zero_and_failed_delivery_before_recovery(self) -> None:
        self.assertEqual(self.status()["status"], "unconfirmed")
        self.run_submit("review", DAY.isoformat(), "--source", "claude", "--missing", "codex")
        self.assertEqual(self.status()["status"], "unconfirmed")
        self.run_submit("review", DAY.isoformat(), "--source", "claude", "--source", "codex")
        self.assertEqual((self.status()["status"], self.status()["proposal_count"]), ("reviewed", 0))
        with self.events.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            failed = self.save(candidate("manual", "review"), "submit", code=1)
        self.assertEqual(failed["status"], "delivery_failed")
        self.assertEqual(self.status()["coverage"], "reviewed")
        self.assertIn(failed["proposal_id"], self.status()["delivery_errors"])
        recovered = json.loads(self.run_submit("recover"))
        self.assertEqual(recovered[0]["status"], "registered")
        self.assertEqual((self.status()["status"], self.status()["proposal_count"]), ("reviewed", 1))

    def test_replayed_write_without_outbox_acknowledgment_is_existing(self) -> None:
        data = adoption_submit.Candidate.read(candidate("manual", "restart"), DAY)
        receipt = self.save(candidate("manual", "restart"), "stage")
        event = ledger.validate_proposal(data.body)
        event["submission_key"] = data.key
        ledger.append(self.events, self.imports, event)
        self.assertEqual(json.loads(self.run_submit("recover")),
                         [{"proposal_id": receipt["proposal_id"], "status": "existing", "error": None}])
        self.assertEqual(len(ledger.read_rows(self.events)), 1)

    def test_independent_ledgers_project_one_remedy_with_both_evidence_sets(self) -> None:
        first = self.save(candidate("manual", "first"), "submit")
        first_events = self.events
        self.events = self.path / "other.jsonl"
        other = candidate("manual", "second")
        other["failure"] = "Another host, L24"
        second = self.save(other, "submit")
        self.assertEqual(first["proposal_id"], second["proposal_id"])
        self.imports.mkdir()
        (self.imports / "other.jsonl").write_bytes(self.events.read_bytes())
        [item] = ledger.project(ledger.all_rows(first_events, self.imports))
        self.assertEqual(item["proposal_id"], first["proposal_id"])
        self.assertCountEqual(item["evidence"], ["Claude transcript L12", "Codex rollout L43", "Another host, L24"])
        [evidence] = item["supporting_events"]
        [original] = ledger.read_rows(self.events)
        for field in ("id", "source", "host", "ts", "evidence"):
            self.assertEqual(evidence[field], original[field])


if __name__ == "__main__":
    unittest.main()
