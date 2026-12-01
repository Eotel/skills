#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Find completed Codex triage sessions for a retrospective."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys

from hourly_runtime import is_hourly_prompt, own_run
from hourly_shells import stop_reason
from retro import atomic_text
from triage_providers import codex_meta, codex_prompt
from triage_roles import load_roles

JST = timezone(timedelta(hours=9))
DEFAULT_STATE = "~/.cache/orca-session-triage/codex-retro"
DEFAULT_HOURLY = "~/.cache/orca-session-triage/hourly-state.json"


@dataclass(frozen=True)
class Source:
    session: str
    path: str
    role: str
    worktree: str


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def capture(event: dict, state: Path, today: date | None = None) -> None:
    if event.get("hook_event_name") != "Stop" or not event.get("transcript_path"):
        return
    path = Path(event["transcript_path"]).resolve()
    metadata = codex_meta(path)
    session = metadata.get("id")
    if (not path.name.startswith("rollout-") or not session or event.get("session_id") != session
            or not path.name.endswith(f"-{session}.jsonl") or Path(session).name != session
            or not isinstance(metadata.get("cwd"), str)
            or isinstance(metadata.get("source"), dict) and "subagent" in metadata["source"]):
        return
    receipt = state / (today or datetime.now(JST).date()).isoformat() / f"{session}.json"
    if receipt.is_file() and read_json(receipt).get("path") == str(path):
        return
    workspace = Path(metadata["cwd"]).resolve()
    roles = load_roles()
    if not (lead := roles.get("lead")):
        hourly = Path(os.environ.get("TRIAGE_HOURLY_STATE") or DEFAULT_HOURLY).expanduser()
        lead_path = ((read_json(hourly).get("lead") or {}).get("worktree") if hourly.is_file() else None)
    else:
        lead_path = str(lead.workspace)
    hourly_role = roles.get("hourly")
    role = ""
    if (hourly_role is None or hourly_role.workspace == workspace) and is_hourly_prompt(codex_prompt(path)[0]):
        if hourly_role or own_run(os.environ.get("ORCA_CLI_COMMAND", "orca")):
            role = "hourly"
    if not role and lead_path and workspace == Path(lead_path).expanduser().resolve():
        role = "lead"
    if role:
        source = Source(session, str(path), role, workspace.name)
        atomic_text(receipt, json.dumps(asdict(source), ensure_ascii=False) + "\n")


def completed(source: Source, day: date) -> int:
    path = Path(source.path)
    metadata = codex_meta(path)
    origin = metadata.get("source")
    if (source.role not in ("lead", "hourly", "worker") or metadata.get("id") != source.session
            or Path(metadata["cwd"]).name != source.worktree
            or (isinstance(origin, dict) and "subagent" in origin)):
        raise ValueError("rollout metadata does not match this root session")
    count = 0
    with path.open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                break
            if b'"task_complete"' not in line:
                continue
            row = json.loads(line)
            event = row.get("payload") or {}
            if row.get("type") != "event_msg" or event.get("type") != "task_complete" or event.get("error"):
                continue
            timestamp = datetime.fromisoformat(row["timestamp"])
            if timestamp.tzinfo is None:
                raise ValueError("completion has no time zone")
            count += timestamp.astimezone(JST).date() == day
    return count


def sources(day: date, state: Path, manifest: Path | None) -> dict:
    if manifest:
        inventory = read_json(manifest)
        if inventory["date"] != day.isoformat():
            raise ValueError("inventory date differs from review date")
        rows = inventory["sessions"]
        missing = inventory["unresolved"].copy()
    else:
        recorded = {path.name: read_json(path)
                    for attempt in (day - timedelta(days=1), day)
                    for path in sorted((state / attempt.isoformat()).glob("*.json"))}
        rows = list(recorded.values())
        missing = {}
    seen: set[str] = set()
    ready = []
    for row in rows:
        if row["session"] in seen:
            raise ValueError(f"duplicate session in inventory: {row['session']}")
        seen.add(row["session"])
        try:
            source = Source(**row)
            count = completed(source, day)
            if count:
                ready.append({**asdict(source), "completed_turns": count})
            elif manifest:
                missing[source.session] = "no successful completion on this JST date"
        except (OSError, ValueError, KeyError, TypeError) as error:
            missing[row["session"]] = str(error)
    return {"date": day.isoformat(), "sources": ready, "missing": missing,
            "coverage": "unconfirmed" if missing or not manifest else "confirmed"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=os.environ.get("ORCA_CODEX_RETRO_STATE") or DEFAULT_STATE)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("capture", help="read a Codex Stop event from stdin")
    listing = commands.add_parser("sources", help="list root sessions with a completed turn")
    listing.add_argument("date", type=date.fromisoformat, help="completion date in JST")
    listing.add_argument("--inventory", type=Path, help="use a historical session inventory")
    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            event = json.load(sys.stdin)
            if event.get("hook_event_name") == "Stop" and (
                reason := stop_reason(os.environ.get("ORCA_CLI_COMMAND", "orca"), event.get("session_id"))
            ):
                print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
            else:
                capture(event, args.state.expanduser())
        else:
            print(json.dumps(sources(args.date, args.state.expanduser(), args.inventory), ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        print(f"codex-retro: {error}", file=sys.stderr)
        return 0 if args.command == "capture" else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
