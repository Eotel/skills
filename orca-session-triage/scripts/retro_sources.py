#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""List the sources a daily adoption review covers, and the dates still due.

`sources DATE` prints, for that JST date, every hourly triage run scheduled on
it, every earlier run whose transcript continues into it, and every lead
session with records on it, each with its transcript; then the labels
`adoption-submit review` already recorded and the labels still unreviewed.
Earlier runs are looked up as far back as three days. A run that started no
session is listed under `absent`; a started run whose transcript is gone, or a
run or lead transcript that cannot be read, keeps its label with an empty path,
to be recorded as missing. On today's date a run still in
progress is also named under `running`; it stays unreviewed until a review
after it finishes records it.

`due` prints each date of the last `--days` days before today, from `--since`
on, that still has an unreviewed source and exits 0, or exits 1 when none is
due. An effect review due in the adoption ledger also starts the daily review.
When it cannot
read the sources it also exits 0, since Orca records a failed precheck only as
a skipped run: the review starts and reports the error.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from typing import Any

import hourly_runtime
import hourly_state
import triage_providers
import triage_roles

JST = timezone(timedelta(hours=9))
FIRST_REVIEWED = date(2026, 12, 2)
RUN_PAGE = 100
LONGEST_RUN = timedelta(days=3)
UNREADABLE = object()


@dataclass(frozen=True)
class Source:
    label: str
    role: str
    provider: str
    session: str
    worktree: str
    path: str


@dataclass
class Day:
    date: str
    sources: list[Source] = field(default_factory=list)
    absent: dict[str, str] = field(default_factory=dict)
    recorded: list[str] = field(default_factory=list)
    recorded_missing: list[str] = field(default_factory=list)
    running: list[str] = field(default_factory=list)

    @property
    def unreviewed(self) -> list[str]:
        def settled(label: str) -> bool:
            return label in self.recorded or any(
                entry == label or entry.startswith(f"{label}:") for entry in self.recorded_missing)
        return [source.label for source in self.sources if not settled(source.label)]

    def report(self) -> dict[str, Any]:
        return {"date": self.date, "sources": [asdict(source) for source in self.sources],
                "absent": self.absent, "running": self.running, "recorded": self.recorded,
                "recorded_missing": self.recorded_missing, "unreviewed": self.unreviewed}


def day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time(), JST)
    return start, start + timedelta(days=1)


def epoch_ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def run_workspace(run: dict[str, Any]) -> str:
    return Path(hourly_runtime.workspace_path(run.get("workspaceId")) or "-").name


def run_label(run: dict[str, Any]) -> str:
    at = datetime.fromtimestamp((run.get("scheduledFor") or run["startedAt"]) / 1000, JST)
    return f"hourly {run_workspace(run)} {at:%Y-%m-%d %H:%M}"


def automation_history(orca: str, start: datetime, end: datetime) -> Iterator[dict[str, Any]]:
    """Hourly triage runs including manual starts in [start, end), read a page at a time in Orca's newest-created-first order.

    A run is created at or after its scheduled time, so a page created wholly before start ends the search."""
    low, high = epoch_ms(start), epoch_ms(end)
    for automation in hourly_runtime.hourly_automations(orca):
        cursor: str | None = None
        while True:
            page = hourly_runtime.orca_result(orca, "automations", "runs", "--id", automation["id"],
                                              "--limit", str(RUN_PAGE), *(["--cursor", cursor] if cursor else []))
            runs = page.get("runs") or []
            for run in runs:
                at = run.get("scheduledFor") or run.get("startedAt")
                if isinstance(at, (int, float)) and low <= at < high:
                    yield run
            cursor = page.get("nextCursor")
            oldest = min((run.get("createdAt") or run.get("scheduledFor") or run.get("startedAt") or 0
                          for run in runs), default=0)
            if not cursor or not runs or oldest < low:
                break


def lead_workspace(configured: Path | None) -> Path | None:
    if configured:
        return configured.expanduser().resolve()
    if role := triage_roles.load_roles().get("lead"):
        return role.workspace
    lead = hourly_state.appointed_lead(hourly_state.read(Path(hourly_state.DEFAULT_STATE).expanduser()))
    return lead.expanduser().resolve() if lead else None


def parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def latest_time(path: Path, window: int = 1 << 18) -> datetime | None:
    """The latest timestamp among the complete records of the file's final window; records are not always
    written in time order."""
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - window))
        lines = stream.read().split(b"\n")[1:]
    moments = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and (moment := parse_time(row.get("timestamp"))):
            moments.append(moment)
    return max(moments, default=None)


def lead_sources(workspace: Path, day: date, home: Path) -> Iterator[Source]:
    """Root sessions of the lead workspace whose records span part of the day."""
    start, end = day_bounds(day)
    for provider in triage_providers.PROVIDERS.values():
        paths = {path.resolve(): path for path in provider.paths(workspace, home, start.timestamp())}
        for path in sorted(paths.values()):
            try:
                origin = triage_providers.codex_meta(path).get("source") if provider.agent_id == "codex" else None
                if isinstance(origin, dict) and "subagent" in origin:
                    continue
                begun = parse_time(provider.first_prompt(path)[1])
                ended = latest_time(path)
                identifier = provider.session_id(path)
            except (OSError, UnicodeError, ValueError):
                yield Source(f"lead {provider.agent_id}:{path.stem}", "lead", provider.agent_id, "", workspace.name, "")
                continue
            if (begun and begun >= end) or (ended and ended < start):
                continue
            yield Source(f"lead {provider.agent_id}:{identifier}", "lead", provider.agent_id, identifier,
                         workspace.name, str(path))


def recorded(adoption_submit: str, day: date) -> tuple[list[str], list[str]]:
    out = subprocess.run([adoption_submit, "status", day.isoformat()], capture_output=True, text=True,
                         check=True, timeout=60).stdout
    status = json.loads(out)
    return list(status.get("sources") or []), list(status.get("missing") or [])


def continues_into(path: Path, start: datetime) -> bool:
    try:
        return path.stat().st_mtime >= start.timestamp() and (latest_time(path) or start) >= start
    except OSError:
        return False


def collect(day: date, *, orca: str, adoption_submit: str, lead: Path | None, home: Path, today: date,
            resolve: bool = True, sessions: dict[str, Any] | None = None) -> Day:
    """The day's sources. With resolve=False, a started run scheduled on the day is not looked up, since its
    label alone settles whether it is reviewed; `sessions` caches the lookups across days."""
    start, end = day_bounds(day)
    sessions = {} if sessions is None else sessions
    result = Day(day.isoformat())
    runs = list(automation_history(orca, start - LONGEST_RUN, max(end, datetime.now(JST))))
    schedule = triage_providers.RunSchedule(runs, sessions.values())
    for run in runs:
        if run.get("trigger", "scheduled") != "scheduled" or (run.get("scheduledFor") or run["startedAt"]) >= epoch_ms(end):
            continue
        status = run.get("status") or ""
        if status == "skipped_precheck":
            continue
        label = run_label(run)
        earlier = (run.get("scheduledFor") or run["startedAt"]) < epoch_ms(start)
        started = status in hourly_runtime.STARTED or bool(run.get("dispatchedAt"))
        session = None
        unreadable = False
        if earlier or resolve or not started:
            key = run.get("id") or label
            if key not in sessions:
                try:
                    sessions[key] = triage_providers.scheduled_session(
                        run, home, until=schedule.until(run), schedule=schedule)
                except (OSError, UnicodeError, ValueError):
                    sessions[key] = UNREADABLE
            unreadable = sessions[key] is UNREADABLE
            session = None if unreadable else sessions[key]
        if earlier and not unreadable and not (session and continues_into(session.path, start)):
            continue
        if status == "dispatched" and day >= today:
            result.running.append(label)
        usage = run.get("usage") or {}
        if session:
            result.sources.append(Source(label, "hourly", session.provider.agent_id, session.id,
                                         run_workspace(run), str(session.path)))
        elif started or unreadable:
            result.sources.append(Source(label, "hourly", usage.get("provider") or "",
                                         usage.get("providerSessionId") or "", run_workspace(run), ""))
        else:
            result.absent[label] = f"{status}: no session started"
    if lead:
        result.sources.extend(lead_sources(lead, day, home))
    result.sources.sort(key=lambda source: source.label)
    result.recorded, result.recorded_missing = recorded(adoption_submit, day)
    return result


def default_adoption_submit() -> str:
    briefs_bin = os.environ.get("ORCA_BRIEFS_BIN")
    base = Path(briefs_bin) if briefs_bin else Path.home() / ".local/share/eotel-harness/current/bin"
    return str(base / "adoption-submit")


def due_effect_count(today: date) -> int:
    configured = os.environ.get("ADOPTION_TRIAGE_SCRIPT")
    ledger = Path(configured or "~/.agents/skills/adoption-triage/scripts/ledger.py").expanduser()
    if not configured and not ledger.exists():
        return 0
    paths = [part for key, flag in (("ADOPTION_TRIAGE_EVENTS", "--events"), ("ADOPTION_TRIAGE_IMPORTS", "--imports"))
             if (value := os.environ.get(key)) for part in (flag, str(Path(value).expanduser()))]
    result = subprocess.run([sys.executable, str(ledger), *paths, "effect-due", "--as-of", today.isoformat()],
                            capture_output=True, text=True, timeout=20)
    if result.returncode:
        raise ValueError(f"effect-due: {result.stderr.strip() or f'exit {result.returncode}'}")
    return len(json.loads(result.stdout)["items"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--orca", default=os.environ.get("ORCA_CLI_COMMAND") or "orca",
                        help="Orca CLI executable (default: $ORCA_CLI_COMMAND or orca)")
    parser.add_argument("--adoption-submit", default=default_adoption_submit(),
                        help="adoption-submit executable (default: $ORCA_BRIEFS_BIN or the current Harness release)")
    parser.add_argument("--lead-workspace", type=Path,
                        help="lead workspace (default: the lead role, else the appointed lead in hourly-state.json)")
    parser.add_argument("--today", type=date.fromisoformat, default=datetime.now(JST).date(),
                        help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("sources", help="list one JST date's sources and their review state")
    listing.add_argument("date", type=date.fromisoformat)
    due = commands.add_parser("due", help="list the dates with an unreviewed source; exit 1 when none")
    due.add_argument("--days", type=int, default=7, help="dates before today to check (default: 7)")
    due.add_argument("--since", type=date.fromisoformat, default=FIRST_REVIEWED,
                     help=f"first date the daily review covers; earlier dates are never due (default: "
                          f"{FIRST_REVIEWED}, the first date the historical hourly queue no longer received)")
    args = parser.parse_args(argv)
    home = Path.home()
    try:
        lead = lead_workspace(args.lead_workspace)
        if args.command == "sources":
            day = collect(args.date, orca=args.orca, adoption_submit=args.adoption_submit, lead=lead, home=home,
                          today=args.today)
            print(json.dumps(day.report(), ensure_ascii=False))
            return 0
        first = max(args.today - timedelta(days=args.days), args.since)
        found = False
        sessions: dict[str, Any] = {}
        for offset in range((args.today - first).days, 0, -1):
            day = collect(args.today - timedelta(days=offset), orca=args.orca, adoption_submit=args.adoption_submit,
                          lead=lead, home=home, today=args.today, resolve=False, sessions=sessions)
            if pending := day.unreviewed:
                found = True
                print(f"{day.date}: {len(pending)} of {len(day.sources)} sources unreviewed")
        effects = due_effect_count(args.today)
        if effects:
            print(f"effect reviews due: {effects}")
        if not found and not effects:
            print(f"no date from {first} to yesterday has an unreviewed source")
        return 0 if found or effects else 1
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"retro-sources: {error}", file=sys.stderr)
        return 0 if args.command == "due" else 2


if __name__ == "__main__":
    raise SystemExit(main())
