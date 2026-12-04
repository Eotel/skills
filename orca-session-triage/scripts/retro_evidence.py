#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Read bounded excerpts from local provider logs without resuming their sessions."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sys

JST = timezone(timedelta(hours=9))

SIGNALS = re.compile(r"failed|error|denied|not found|missing|失敗|拒否|修正|再試行|重複|完了|不足|止ま", re.I)


def text_blocks(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(str(part.get("text", "")) or text_blocks(part.get("content"))
                     for part in content if isinstance(part, dict))


def visible_text(row: dict, provider: str) -> str:
    if provider == "claude":
        if row.get("isSidechain") or row.get("type") not in ("user", "assistant"):
            return ""
        return text_blocks((row.get("message") or {}).get("content"))
    payload = row.get("payload") or {}
    if row.get("type") == "response_item":
        kind = payload.get("type")
        if kind == "message" and payload.get("role") in ("user", "assistant"):
            return text_blocks(payload.get("content"))
        if kind in ("function_call_output", "custom_tool_call_output"):
            return text_blocks(payload.get("output"))
    if row.get("type") == "event_msg":
        if payload.get("type") == "task_complete":
            return payload.get("last_agent_message") or ""
        if payload.get("type") == "item_completed":
            item = payload.get("item") or {}
            if item.get("type") == "CommandExecution":
                return item.get("aggregated_output") or ""
    return ""


def on_day(row: dict, day: date) -> bool:
    try:
        moment = datetime.fromisoformat(str(row.get("timestamp")).replace("Z", "+00:00"))
    except ValueError:
        return False
    return moment.tzinfo is not None and moment.astimezone(JST).date() == day


def evidence_page(path: Path, provider: str, cursor: dict | None = None, *,
                  terms: tuple[str, ...] = (), lines: frozenset[int] = frozenset(),
                  limit: int = 24, day: date | None = None) -> dict:
    rows = []
    pattern = re.compile("|".join(map(re.escape, terms)), re.I) if terms else SIGNALS
    with path.open("rb") as stream:
        stat = path.stat()
        identity = [stat.st_dev, stat.st_ino]
        offset, number = 0, 0
        seen: set[str] = set()
        if cursor is not None:
            offset, number = cursor["offset"], cursor["line"]
            if cursor["identity"] != identity or not 0 <= offset <= stat.st_size:
                raise ValueError("source changed or was truncated; start with a fresh cursor")
            stream.seek(max(0, offset - 256))
            if hashlib.sha256(stream.read(min(256, offset))).hexdigest() != cursor["tail"]:
                raise ValueError("source changed before the checkpoint; start with a fresh cursor")
            seen.update(cursor["seen"])
        stream.seek(offset)
        while len(rows) < limit and (line := stream.readline()).endswith(b"\n"):
            offset = stream.tell()
            number += 1
            if lines and number not in lines:
                if number > max(lines):
                    break
                continue
            row = json.loads(line)
            if day and not on_day(row, day):
                continue
            content = re.sub(r"\s+", " ", visible_text(row, provider)).strip()
            match = pattern.search(content)
            if not content or (match is None and not lines):
                continue
            start = max(0, match.start() - 140) if match else 0
            excerpt = content[start:start + 500]
            key = hashlib.sha256(excerpt.encode()).hexdigest()[:24]
            if not lines and key in seen:
                continue
            seen.add(key)
            rows.append({"line": number, "at": row.get("timestamp"), "excerpt": excerpt})
        stream.seek(max(0, offset - 256))
        tail = hashlib.sha256(stream.read(min(256, offset))).hexdigest()
    return {"rows": rows, "remaining": offset < stat.st_size,
            "next": {"identity": identity, "offset": offset, "line": number,
                     "tail": tail, "seen": sorted(seen)}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--provider", choices=("claude", "codex"), required=True)
    parser.add_argument("--cursor", type=Path, help="read the prior response's next object")
    parser.add_argument("--match", action="append", default=[])
    parser.add_argument("--line", type=int, action="append", default=[])
    parser.add_argument("--date", type=date.fromisoformat, help="only records written on this JST date")
    args = parser.parse_args(argv)
    try:
        cursor = json.loads(args.cursor.read_text(encoding="utf-8")) if args.cursor else None
        print(json.dumps(evidence_page(args.path, args.provider, cursor, terms=tuple(args.match),
                                       lines=frozenset(args.line), day=args.date),
                         ensure_ascii=False))
    except (OSError, KeyError, ValueError, TypeError) as exc:
        print(f"retro-evidence: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
