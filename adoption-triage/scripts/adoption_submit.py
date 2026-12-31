#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Submit a proposal, retry saved drafts, or inspect review coverage."""

from __future__ import annotations

import argparse
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
from typing import Literal, TypedDict
import uuid

import ledger


PROVIDERS = ("claude", "codex")
JST = timezone(timedelta(hours=9))
Delivery = Literal["staged", "registered", "existing", "delivery_failed"]


class Receipt(TypedDict):
    proposal_id: str
    status: Delivery
    error: str | None


@dataclass(frozen=True)
class Candidate:
    key: str
    provider: str
    session: str
    day: date
    body: dict

    @classmethod
    def read(cls, value: object, day: date) -> Candidate:
        fields = {"key", "provider", "session", "worktree", "fact", "proposal", "reason",
                  "priority", "target", "failure", "resolution"}
        if not isinstance(value, dict) or not fields <= value.keys() <= fields | {"effect_plan"}:
            raise ValueError(f"candidate requires: {', '.join(sorted(fields))}")
        key = ledger.required_text(value["key"], "key", 160)
        provider = value["provider"]
        if provider not in (*PROVIDERS, "manual"):
            raise ValueError("provider must be claude, codex, or manual")
        session = ledger.required_text(value["session"], "session", 240)
        if provider != "manual":
            session = str(uuid.UUID(session))
        failure, resolution = (ledger.required_text(value[field], field, 1000)
                               for field in ("failure", "resolution"))
        if failure == resolution:
            raise ValueError("failure and resolution need distinct evidence references")
        body: dict = {field: ledger.required_text(value[field], field, 500 if field == "target" else 4000)
                      for field in ("fact", "proposal", "reason", "priority", "target")}
        body.update(proposal_id=ledger.submission_id(key), recommendation="adopt",
                    source={"session": session, "worktree": value["worktree"]},
                    evidence=[failure, resolution])
        if "effect_plan" in value:
            body["effect_plan"] = ledger.validate_effect_plan(value["effect_plan"])
        ledger.validate_proposal(body)
        return cls(key, provider, session, day, body)


@contextmanager
def open_outbox(path: Path, *, create: bool = False) -> Generator[sqlite3.Connection, None, None]:
    if create:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=2)) as database:
        if create:
            database.executescript("""
                CREATE TABLE IF NOT EXISTS drafts (
                    provider TEXT NOT NULL,
                    session TEXT NOT NULL,
                    day TEXT NOT NULL,
                    key TEXT NOT NULL,
                    proposal_id TEXT NOT NULL,
                    body TEXT,
                    status TEXT NOT NULL DEFAULT 'staged',
                    error TEXT,
                    PRIMARY KEY (provider, session, day, key)
                );
                CREATE INDEX IF NOT EXISTS drafts_unsent ON drafts (provider, session) WHERE body IS NOT NULL;
                CREATE TABLE IF NOT EXISTS reviews (
                    day TEXT PRIMARY KEY,
                    sources TEXT NOT NULL,
                    missing TEXT NOT NULL
                );
            """)
        yield database


@dataclass(frozen=True)
class Outbox:
    path: Path
    events: Path
    imports: Path

    def stage(self, candidate: Candidate) -> int:
        key = (candidate.provider, candidate.session, candidate.day.isoformat(), candidate.key)
        with open_outbox(self.path, create=True) as database, database:
            database.execute("""
                INSERT OR IGNORE INTO drafts (provider, session, day, key, proposal_id, body)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (*key, candidate.body["proposal_id"], json.dumps(candidate.body, ensure_ascii=False)))
            return database.execute("""
                SELECT rowid FROM drafts WHERE provider = ? AND session = ? AND day = ? AND key = ?
            """, key).fetchone()[0]

    def deliver(self, database: sqlite3.Connection, row_id: int) -> Receipt:
        key, proposal_id, body = database.execute("""
            SELECT key, proposal_id, body FROM drafts WHERE rowid = ?
        """, (row_id,)).fetchone()
        if body is None:
            return {"proposal_id": proposal_id, "status": "existing", "error": None}
        row = ledger.validate_proposal(json.loads(body))
        row["submission_key"] = key
        status: Delivery
        error: str | None = None
        try:
            result = ledger.append(self.events, self.imports, row)
            status = "registered" if result["id"] == row["id"] else "existing"
            body = None
        except (OSError, ValueError) as exc:
            status = "delivery_failed"
            error = str(exc)[:500]
        with database:
            updated = database.execute("""
                UPDATE drafts SET body = ?, status = ?, error = ? WHERE rowid = ? AND body IS NOT NULL
            """, (body, status, error, row_id))
        if not updated.rowcount:
            return {"proposal_id": proposal_id, "status": "existing", "error": None}
        return {"proposal_id": proposal_id, "status": status, "error": error}

    def retry(self, provider: str | None = None, session: str | None = None) -> list[Receipt]:
        if not self.path.is_file():
            return []
        with open_outbox(self.path) as database:
            rows = database.execute("""
                SELECT rowid FROM drafts WHERE body IS NOT NULL
                AND (? IS NULL OR (provider = ? AND session = ?)) ORDER BY rowid
            """, (provider, provider, session)).fetchall()
            return [self.deliver(database, row_id) for (row_id,) in rows]

    def review(self, day: date, sources: list[str], missing: list[str]) -> None:
        with open_outbox(self.path, create=True) as database, database:
            database.execute("INSERT OR REPLACE INTO reviews VALUES (?, ?, ?)",
                             (day.isoformat(), json.dumps(sources), json.dumps(missing)))

    def status(self, day: date) -> dict:
        review, rows = None, []
        if self.path.is_file():
            with open_outbox(self.path) as database:
                review = database.execute("SELECT sources, missing FROM reviews WHERE day = ?",
                                          (day.isoformat(),)).fetchone()
                rows = database.execute("SELECT proposal_id, status, error FROM drafts WHERE day = ?",
                                        (day.isoformat(),)).fetchall()
        sources, missing = map(json.loads, review) if review else ([], [])
        delivered = sorted({proposal_id for proposal_id, status, _ in rows if status in ("registered", "existing")})
        failed = {proposal_id: error for proposal_id, status, error in rows if status == "delivery_failed"}
        pending = sorted({proposal_id for proposal_id, status, _ in rows if status == "staged"})
        coverage = "unconfirmed" if not review or missing else "reviewed"
        status = "delivery_failed" if failed else "pending" if pending else coverage
        return {"date": day.isoformat(), "status": status, "coverage": coverage, "sources": sources,
                "missing": missing, "proposal_count": len(delivered), "proposal_ids": delivered,
                "pending": pending, "delivery_errors": failed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outbox", type=Path, default=os.getenv("ADOPTION_OUTBOX"))
    parser.add_argument("--events", type=Path, default=os.getenv("ADOPTION_TRIAGE_EVENTS"))
    parser.add_argument("--imports", type=Path, default=os.getenv("ADOPTION_TRIAGE_IMPORTS"))
    commands = parser.add_subparsers(dest="command", required=True)
    for action, help_text in (("submit", "save and deliver one candidate"), ("stage", "save for Stop or recovery")):
        action_parser = commands.add_parser(action, help=help_text)
        action_parser.add_argument("file", type=Path)
        action_parser.add_argument("--date", type=date.fromisoformat, default=datetime.now(JST).date())
    commands.add_parser("recover", help="retry every saved draft")
    stop = commands.add_parser("stop", help="retry the current session's saved drafts")
    stop.add_argument("--provider", choices=PROVIDERS, required=True)
    status = commands.add_parser("status", help="show coverage and delivery for a JST date")
    status.add_argument("date", type=date.fromisoformat)
    review = commands.add_parser("review", help="record the inspected and missing sources for a JST date")
    review.add_argument("date", type=date.fromisoformat)
    review.add_argument("--source", action="append", default=[])
    review.add_argument("--missing", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        if (args.events is None) != (args.imports is None):
            raise ValueError("--events and --imports must be supplied together")
        events = (args.events or ledger.DEFAULT_EVENTS).expanduser()
        outbox = Outbox((args.outbox or events.with_suffix(".outbox.sqlite3")).expanduser(), events,
                        (args.imports or ledger.DEFAULT_IMPORTS).expanduser())
        if args.command in ("stage", "submit"):
            candidate = Candidate.read(json.loads(args.file.read_text(encoding="utf-8")), args.date)
            row_id = outbox.stage(candidate)
            if args.command == "stage":
                print(json.dumps({"proposal_id": candidate.body["proposal_id"], "status": "staged"}))
                return 0
            with open_outbox(outbox.path) as database:
                receipt = outbox.deliver(database, row_id)
            print(json.dumps(receipt, ensure_ascii=False))
            return int(receipt["status"] == "delivery_failed")
        if args.command == "stop":
            event = json.load(sys.stdin)
            if event.get("hook_event_name") == "Stop":
                for receipt in outbox.retry(args.provider, str(uuid.UUID(event["session_id"]))):
                    if receipt["error"]:
                        print(f"adoption-submit: {receipt['proposal_id']}: {receipt['error']}", file=sys.stderr)
            return 0
        if args.command == "recover":
            receipts = outbox.retry()
            print(json.dumps(receipts, ensure_ascii=False))
            return int(any(item["status"] == "delivery_failed" for item in receipts))
        if args.command == "review":
            if not (args.source or args.missing) or any(not part.strip() for part in (*args.source, *args.missing)):
                raise ValueError("review requires at least one nonempty --source or --missing")
            outbox.review(args.date, args.source, args.missing)
        print(json.dumps(outbox.status(args.date), ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error) as exc:
        print(f"adoption-submit: {exc}", file=sys.stderr)
        return 0 if args.command == "stop" else 1


if __name__ == "__main__":
    raise SystemExit(main())
