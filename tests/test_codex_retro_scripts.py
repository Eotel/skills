from __future__ import annotations

from datetime import date
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orca-session-triage/scripts"))

import codex_retro

DAY = date(2026, 11, 30)


def record(kind: str, payload: dict, at: str = "2026-11-30T14:59:59Z") -> str:
    return json.dumps({"timestamp": at, "type": kind, "payload": payload}) + "\n"


class CodexRetrospectiveTests(unittest.TestCase):
    def test_stop_references_lead_and_hourly_once_and_completion_uses_jst(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            roles = root / "roles.json"
            roles.write_text(json.dumps({name: {"workspace": str(root / name)} for name in ("lead", "hourly")}))
            state = root / "state"
            with patch.dict("os.environ", {"ORCA_TRIAGE_ROLES": str(roles)}):
                for name in ("lead", "hourly", "worker", "child"):
                    path = root / f"rollout-2026-11-30-{name}.jsonl"
                    path.write_text(record("session_meta", {"id": name, "cwd": str(root / name),
                                                            "source": {"subagent": {}} if name == "child" else "cli"})
                                    + record("event_msg", {"type": "user_message",
                                                           "message": "orca-session-triage hourly" if name != "lead"
                                                           else "Continue coordination"}))
                    payload = {"hook_event_name": "Stop", "session_id": name, "transcript_path": str(path)}
                    codex_retro.capture(payload, state, DAY)
                    codex_retro.capture({**payload, "stop_hook_active": True}, state, DAY)
                    with path.open("a") as stream:
                        stream.write(record("event_msg", {"type": "task_complete", "turn_id": "next-day"},
                                            "2026-11-30T15:00:00Z"))
                        if name == "lead":
                            stream.write(record("event_msg", {"type": "task_complete", "turn_id": "same-day"}))
                        stream.write('{"incomplete":')
            self.assertEqual(sorted(path.name for path in (state / DAY.isoformat()).iterdir()),
                             ["hourly.json", "lead.json"])
            same_day = codex_retro.sources(DAY, state, None)
            self.assertEqual([(item["role"], item["completed_turns"]) for item in same_day["sources"]], [("lead", 1)])
            self.assertEqual(same_day["coverage"], "unconfirmed")
            following_day = codex_retro.sources(date(2026, 12, 1), state, None)
            self.assertEqual([item["role"] for item in following_day["sources"]], ["hourly", "lead"])

    def test_historical_inventory_never_marks_missing_or_interrupted_sources_confirmed(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            transcript = root / "rollout-worker.jsonl"
            transcript.write_text(record("session_meta", {"id": "worker", "cwd": "/w/worker"})
                                  + record("event_msg", {"type": "task_complete", "error": "interrupted"}))
            inventory = root / "inventory.json"
            inventory.write_text(json.dumps({"date": str(DAY), "unresolved": {"02:00": "no schedule record"},
                                            "sessions": [{"role": "worker", "session": "worker",
                                                          "path": str(transcript), "worktree": "worker"}]}))
            result = codex_retro.sources(DAY, root, inventory)
            self.assertEqual(result["sources"], [])
            self.assertEqual(result["coverage"], "unconfirmed")
            self.assertEqual(set(result["missing"]), {"02:00", "worker"})
