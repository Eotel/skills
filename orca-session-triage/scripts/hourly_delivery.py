#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Check hourly ask handoffs and tracker changes against existing delivery records."""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

import inbox_read
import json_output
import timeline


FILENAME = "hourly-delivery.json"
MARKER = re.compile(r"(?m)^定時引き継ぎ (ask:[^\s]+|tracker:[a-f0-9]{16})$")
LAYOUT = re.compile(r"(?:[\s*_`:：・、,|]|-(?!\d))+")
TALLY = re.compile(r"(ask|tracker)の送達記録送達済み(-?\d+)件受理のみ(-?\d+)件未確認(-?\d+)件([（(]今回取得できず[）)])?")
DELIVERED = "delivered"
QUEUED = "queued"
PENDING = "pending"
AnyJson = dict[str, Any] | list[dict[str, Any]] | None


@dataclass(frozen=True)
class Logs:
    inbox: Path
    board: Path
    answers: Path

    @classmethod
    def current(cls) -> Logs:
        board = Path(os.environ.get("ORCA_BOARD_EVENTS") or timeline.BOARD_EVENTS).expanduser()
        return cls(inbox_read.paths()[0], board, inbox_read.answers_path())


def load(path: Path) -> AnyJson:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def tail(path: Path, offset: int) -> tuple[list[dict[str, Any]], int]:
    records = []
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            offset = offset if offset <= size else 0
            stream.seek(offset)
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                offset += len(line)
                if (record := inbox_read.entry(line)) is not None:
                    records.append(record)
    except FileNotFoundError:
        return [], 0
    return records, offset


def message(item: dict[str, Any]) -> str:
    header = f"定時引き継ぎ {item['ref']}"
    if item["kind"] == "ask":
        return f"{header}\nask {item['key']}（{item['source']}）を確認してください。"
    return "\n".join(filter(None, [header, f"tracker {item['change']} {item['key']}", item["text"], item["fix"]]))


def state(item: dict[str, Any]) -> str:
    return (item.get("receipt") or {}).get("state", PENDING)


def apply_events(items: dict[str, dict[str, Any]], records: Iterable[dict[str, Any]],
                 sender: inbox_read.Sender, *, board: bool) -> None:
    for record in records:
        if not record.get("id") or not isinstance(text := record.get("text"), str):
            continue
        if board:
            stages = record.get("delivery")
            if (record.get("type") != "send" or record.get("source") != "send"
                    or not isinstance(stages, list) or "input_accepted" not in stages):
                continue
            status = DELIVERED if "turn_started" in stages else QUEUED
        else:
            if (record.get("kind") not in ("ask", "info") or not sender.sent(record)
                    or record.get("host") != sender.host):
                continue
            status = DELIVERED
        for ref in MARKER.findall(text):
            if (item := items.get(ref)) is None or state(item) == DELIVERED or message(item) not in text:
                continue
            if board and record.get("to") not in item.get("handles", []):
                continue
            item["receipt"] = {"source": "board" if board else "inbox", "id": record["id"],
                               "at": record.get("ts"), "state": status}


def refresh(snapshot: dict[str, Any], logs: Logs) -> dict[str, Any]:
    items = {item["ref"]: dict(item) for item in snapshot["items"]}
    inbox, inbox_offset = tail(logs.inbox, snapshot["inbox_offset"])
    board, board_offset = tail(logs.board, snapshot["board_offset"])
    sender = inbox_read.Sender(snapshot["sender"], snapshot["sender_host"])
    apply_events(items, board, sender, board=True)
    apply_events(items, inbox, sender, board=False)
    asks = [item for item in items.values() if item["kind"] == "ask" and state(item) != DELIVERED]
    if asks:
        answers = inbox_read.delivered_records(logs.answers)
        for item in asks:
            key = item["key"]
            refs = [f"{key}:{number}" for number in item["questions"]] or [key]
            receipts = [answers[key]] if key in answers else [answers[ref] for ref in refs if ref in answers]
            if receipts and (key in answers or len(receipts) == len(refs)):
                item["receipt"] = {"source": "ask-answers", "id": [record["id"] for record in receipts],
                                   "at": [record.get("ts") for record in receipts], "state": DELIVERED}
    return {**snapshot, "items": list(items.values()), "inbox_offset": inbox_offset, "board_offset": board_offset}


def record_end(path: Path) -> int:
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            if size:
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) == b"\n":
                    return size
    except FileNotFoundError:
        pass
    return 0


def handles_by_workspace(scan: AnyJson) -> dict[str, list[str]]:
    candidates: dict[str, list[list[str]]] = {}
    for row in scan if isinstance(scan, list) else []:
        if not row.get("path"):
            continue
        path = Path(row["path"])
        repo = Path(row.get("repo") or path.parent.name).name
        handles = [terminal["handle"] for terminal in row.get("terminals", [])
                   if terminal.get("handle") and not terminal.get("disconnected")]
        for workspace in {str(path), path.name, f"{repo}/{path.name}"}:
            candidates.setdefault(workspace, []).append(handles)
    return {workspace: found[0] for workspace, found in candidates.items() if len(found) == 1}


def prepare(directory: Path, *, previous: Path | None, sender: str, logs: Logs | None = None) -> dict[str, Any]:
    logs = logs or Logs.current()
    earlier = load(previous / FILENAME) if previous else None
    handles = handles_by_workspace(load(directory / "scan.json"))
    if isinstance(earlier, dict):
        for item in earlier["items"]:
            if current := handles.get(item.get("workspace")):
                item["handles"] = list(dict.fromkeys([*item.get("handles", []), *current]))
    history = refresh(earlier, logs) if isinstance(earlier, dict) else {
        "items": [], "inbox_offset": record_end(logs.inbox), "board_offset": record_end(logs.board),
    }
    known = {item["ref"]: item for item in history["items"]}
    rows = load(directory / "open-asks.json")
    asks = [] if isinstance(rows, list) else [item for item in history["items"] if item["kind"] == "ask"]
    for row in rows if isinstance(rows, list) else []:
        if not row.get("id"):
            continue
        ref = "ask:" + row["id"]
        asks.append({"ref": ref, "kind": "ask", "key": row["id"], "source": row.get("source") or "受信箱",
                     "questions": [question["number"] for question in row.get("open_questions", [])],
                     "receipt": known.get(ref, {}).get("receipt")})
    tracker = {item["key"]: item for item in history["items"]
               if item["kind"] == "tracker" and state(item) != DELIVERED}
    gaps = load(directory / "tracker-gaps.json")
    if isinstance(gaps, dict):
        ignored = {row["key"] for row in gaps.get("gaps", []) if row.get("ignored")}
        for key in ignored:
            tracker.pop(key, None)
        for change in ("new", "gone"):
            for row in gaps.get(change, []):
                key = row["key"]
                if row.get("ignored") or key in ignored:
                    continue
                digest = hashlib.sha256(f"{directory.name}\n{change}\n{key}".encode()).hexdigest()[:16]
                tracker[key] = {"ref": "tracker:" + digest, "kind": "tracker", "key": key, "change": change,
                                "workspace": row.get("workspace"), "host": row.get("host"),
                                "text": str(row.get("text") or "").strip(), "fix": str(row.get("fix") or "").strip()}
    for item in tracker.values():
        item.setdefault("handles", handles.get(item.get("workspace"), []))
    snapshot = {**history, "items": [*asks, *tracker.values()], "sender": sender,
                "sender_host": inbox_read.Sender.of(Path(sender)).host, "pane": os.environ.get("ORCA_PANE_KEY"),
                "reads_ok": {"ask": isinstance(rows, list), "tracker": isinstance(gaps, dict)}}
    json_output.emit(snapshot, directory / FILENAME)
    return refresh(snapshot, logs)


def check(directory: Path, *, logs: Logs | None = None) -> dict[str, Any]:
    document = load(directory / FILENAME)
    if not isinstance(document, dict):
        raise ValueError(f"定時の送達記録がありません（{directory / FILENAME}）")
    return refresh(document, logs or Logs.current())


def counts(document: dict[str, Any]) -> dict[str, dict[str, int]]:
    return {kind: dict(Counter(state(item) for item in document["items"] if item["kind"] == kind))
            for kind in ("ask", "tracker")}


@dataclass(frozen=True)
class Tally:
    delivered: int
    queued: int
    pending: int
    unread: bool

    def __str__(self) -> str:
        return (f"送達済み {self.delivered} 件・受理のみ {self.queued} 件・未確認 {self.pending} 件"
                + ("（今回取得できず）" if self.unread else ""))


def tallies(document: dict[str, Any]) -> dict[str, Tally]:
    return {kind: Tally(summary.get(DELIVERED, 0), summary.get(QUEUED, 0), summary.get(PENDING, 0),
                        not document["reads_ok"][kind]) for kind, summary in counts(document).items()}


def reported_tallies(report: str) -> dict[str, list[Tally]]:
    """Each kind's tallies the report states, whatever Markdown marks, colons, and spaces it puts between the words."""
    found: dict[str, list[Tally]] = {}
    for kind, delivered, queued, pending, unread in TALLY.findall(LAYOUT.sub("", report)):
        found.setdefault(kind, []).append(Tally(int(delivered), int(queued), int(pending), bool(unread)))
    return found


def summary_lines(document: dict[str, Any]) -> tuple[str, ...]:
    return tuple(f"{kind} の送達記録　{tally}" for kind, tally in tallies(document).items())


def selection(directory: Path, refs: list[str], *, logs: Logs | None = None) -> list[dict[str, Any]]:
    items = {item["ref"]: item for item in check(directory, logs=logs)["items"]}
    selected = []
    for ref in dict.fromkeys(refs):
        if ref not in items:
            raise ValueError(f"この回の送達対象にありません（{ref}）")
        if state(items[ref]) == DELIVERED:
            raise ValueError(f"送達済みです（{ref}）")
        selected.append(items[ref])
    return selected


def report_reason(reads: Path, session: Path, report: str, *, logs: Logs | None = None) -> str | None:
    pane = os.environ.get("ORCA_PANE_KEY")
    if not pane:
        return None
    directory = (reads / "current").resolve()
    marker = session / "hourly-delivery-passed.json"
    previous = load(marker)
    if isinstance(previous, dict) and previous.get("run") == directory.name:
        return None
    snapshot = load(directory / FILENAME)
    if not isinstance(snapshot, dict) or snapshot.get("pane") != pane:
        return None
    if not snapshot["items"] and all(snapshot["reads_ok"].values()):
        return None
    verified = refresh(snapshot, logs or Logs.current())
    reported = reported_tallies(report)
    problems = []
    for kind, tally in tallies(verified).items():
        if kind not in reported:
            problems.append(f"最終報告に {kind} の送達記録の集計を記載してください。\n{kind} の送達記録　{tally}")
        elif wrong := [stated for stated in reported[kind] if stated != tally]:
            problems.append(f"最終報告の {kind} の集計が今の送達記録と異なります。\n"
                            f"報告: {kind} の送達記録　{wrong[-1]}\n今: {kind} の送達記録　{tally}")
    if problems:
        return "\n".join(problems)
    json_output.emit({"run": directory.name, "counts": counts(verified), "items": [
        {"ref": item["ref"], "state": state(item), "receipt": item.get("receipt")} for item in verified["items"]
    ]}, marker)
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", type=Path, default=Path("~/.cache/orca-session-triage/reads/current"))
    parser.add_argument("--json", action="store_true", help="出典を含む全項目を JSON で表示")
    parser.add_argument("--message", action="append", metavar="REF", help="担当に送る tracker 差分の本文を表示")
    args = parser.parse_args(argv)
    directory = args.dir.expanduser()
    try:
        if args.message:
            selected = selection(directory, args.message)
            if any(item["kind"] != "tracker" for item in selected):
                raise ValueError("ask は handoff.py send --delivery で指定してください")
            print("\n\n".join(map(message, selected)))
        else:
            document = check(directory)
            if args.json:
                json_output.emit(document)
            else:
                print(*summary_lines(document), sep="\n")
                for item in document["items"]:
                    print(item["ref"], state(item), item["key"], item.get("workspace") or "指揮", sep=" | ")
        return 0
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"定時の送達記録を確認できません: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
