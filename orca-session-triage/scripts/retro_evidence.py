#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Read bounded excerpts from local provider logs without resuming their sessions."""

from __future__ import annotations

import argparse
from collections import Counter, deque
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import BinaryIO

import codex_inputs

JST = timezone(timedelta(hours=9))

SIGNALS = re.compile(r"failed|error|denied|not found|missing|失敗|拒否|修正|再試行|重複|完了|不足|止ま", re.I)
CLAUDE_META = ("<command-", "<system-reminder", "<task-notification", "<local-command-", "<environment_context")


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


def queued_prompt(prompt: object) -> tuple[str, int]:
    """A queued command's text and how many images it carries."""
    if isinstance(prompt, str):
        return prompt, 0
    parts = [part for part in prompt if isinstance(part, dict)] if isinstance(prompt, list) else []
    return ("\n".join(part["text"] for part in parts if part.get("type") == "text" and isinstance(part.get("text"), str)),
            sum(part.get("type") == "image" for part in parts))


def human_text(row: dict, provider: str, *, image_note: bool = True) -> str:
    if row.get("isSidechain") or row.get("isMeta"):
        return ""
    if provider == "claude":
        if row.get("type") == "queue-operation" and row.get("operation") == "enqueue":
            origin = (row.get("origin") or {}).get("kind")
            content = row.get("content")
            if origin in (None, "human") and isinstance(content, str) and not content.lstrip().startswith(CLAUDE_META):
                return content
        if row.get("type") == "attachment":
            attachment = row.get("attachment") or {}
            origin = attachment.get("origin") or {}
            if attachment.get("type") == "queued_command" and origin.get("kind") == "human":
                said, images = queued_prompt(attachment.get("prompt"))
                return "\n".join(filter(None, (said, f"[画像 {images} 件]" if image_note and images else "")))
        if row.get("type") == "user" and not row.get("isCompactSummary"):
            content = (row.get("message") or {}).get("content")
            if isinstance(content, str):
                return "" if content.lstrip().startswith(CLAUDE_META) else content
            if isinstance(content, list):
                return "\n".join(part["text"] for part in content if isinstance(part, dict)
                                 and part.get("type") == "text" and isinstance(part.get("text"), str)
                                 and not part["text"].lstrip().startswith(CLAUDE_META))
    elif row.get("type") == "response_item":
        return "\n".join(codex_inputs.native_user_input(row.get("payload") or {}))
    elif row.get("type") == "event_msg":
        payload = row.get("payload") or {}
        message = payload.get("message")
        if (payload.get("type") == "user_message" and isinstance(message, str)
                and not message.lstrip().startswith(("# AGENTS.md instructions", codex_inputs.REPLY_OPEN, *CLAUDE_META))):
            return message
    return ""


def row_time(row: dict) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(row.get("timestamp")).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.astimezone(JST) if moment.tzinfo is not None else None


def pending_claude_lines(stream: BinaryIO) -> list[int]:
    queue: deque[tuple[str, int]] = deque()
    delivered: set[int] = set()
    dispatched: Counter[str] = Counter()
    for number, raw in enumerate(stream, 1):
        if not raw.endswith(b"\n"):
            break
        row = json.loads(raw)
        if row.get("type") == "queue-operation":
            operation = row.get("operation")
            content = " ".join(str(row.get("content") or "").split())
            if operation == "enqueue":
                queue.append((content, number))
            elif operation == "popAll":
                queue.clear()
                dispatched.clear()
            elif operation in ("dequeue", "remove"):
                item = (queue[0] if queue else None) if operation == "dequeue" else next(
                    (entry for entry in queue if entry[0] == content), None)
                if item:
                    queue.remove(item)
                    if item[1] in delivered:
                        delivered.remove(item[1])
                    elif operation == "dequeue" or row.get("reason") == "absorbed_mid_turn":
                        dispatched[item[0]] += 1
        elif row.get("type") in ("user", "attachment"):
            content = " ".join(human_text(row, "claude", image_note=False).split())
            if not content:
                continue
            if dispatched[content]:
                dispatched[content] -= 1
                if not dispatched[content]:
                    del dispatched[content]
            elif item := next((entry for entry in queue if entry[0] == content and entry[1] not in delivered), None):
                delivered.add(item[1])
    return [number for _, number in queue if number not in delivered]


def evidence_page(path: Path, provider: str, cursor: dict | None = None, *,
                  terms: tuple[str, ...] = (), lines: frozenset[int] = frozenset(),
                  limit: int = 24, day: date | None = None, human: bool = False) -> dict:
    rows = []
    pattern = re.compile("|".join(map(re.escape, terms)), re.I) if terms else SIGNALS
    with path.open("rb") as stream:
        stat = path.stat()
        identity = [stat.st_dev, stat.st_ino]
        offset, number = 0, 0
        seen: set[str] = set()
        previous_input: list | None = None
        pending: list[int] | None = None
        if cursor is not None:
            offset, number = cursor["offset"], cursor["line"]
            if cursor["identity"] != identity or not 0 <= offset <= stat.st_size:
                raise ValueError("source changed or was truncated; start with a fresh cursor")
            stream.seek(max(0, offset - 256))
            if hashlib.sha256(stream.read(min(256, offset))).hexdigest() != cursor["tail"]:
                raise ValueError("source changed before the checkpoint; start with a fresh cursor")
            seen.update(cursor["seen"])
            previous_input = cursor.get("previous_input")
        if human and provider == "claude":
            if cursor is not None and cursor.get("queue_snapshot_size") == stat.st_size:
                pending = cursor["pending_queue"]
            else:
                stream.seek(0)
                pending = pending_claude_lines(stream)
        stream.seek(offset)
        while len(rows) < limit and (line := stream.readline()).endswith(b"\n"):
            offset = stream.tell()
            number += 1
            if lines and number not in lines:
                if number > max(lines):
                    break
                continue
            row = json.loads(line)
            if pending is not None and row.get("type") == "queue-operation" and number not in pending:
                continue
            at = row_time(row) if human or day else None
            if day and (at is None or at.date() != day):
                continue
            content = re.sub(r"\s+", " ", (human_text if human else visible_text)(row, provider)).strip()
            match = pattern.search(content)
            if not content or (match is None and not lines and (terms or not human)):
                continue
            if human:
                kind = row["type"]
                digest = hashlib.sha256(content.encode()).hexdigest()
                when = at.timestamp() if at else None
                if (provider == "codex" and not lines and previous_input and digest == previous_input[0]
                        and {kind, previous_input[1]} == {"event_msg", "response_item"}
                        and when is not None and previous_input[2] is not None
                        and abs(when - previous_input[2]) <= 3):
                    previous_input = None
                    continue
                previous_input = [digest, kind, when]
                start = max(0, match.start() - 140) if terms and match else 0
                item = {"line": number, "at": at.isoformat() if at else None, "excerpt": content[start:start + 600]}
                if kind == "queue-operation" and not row.get("origin"):
                    item["origin"] = "unconfirmed"
                rows.append(item)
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
    checkpoint = {"identity": identity, "offset": offset, "line": number, "tail": tail, "seen": sorted(seen)}
    if pending is not None:
        checkpoint.update(queue_snapshot_size=stat.st_size, pending_queue=pending)
    elif human:
        checkpoint.update(previous_input=previous_input)
    return {"rows": rows, "remaining": offset < stat.st_size, "next": checkpoint}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--provider", choices=("claude", "codex"), required=True)
    parser.add_argument("--cursor", type=Path, help="read the prior response's next object")
    parser.add_argument("--match", action="append", default=[])
    parser.add_argument("--line", type=int, action="append", default=[])
    parser.add_argument("--date", type=date.fromisoformat, help="only records written on this JST date")
    parser.add_argument("--human", action="store_true", help="list human input, including queued messages, with JST timestamps")
    args = parser.parse_args(argv)
    try:
        cursor = json.loads(args.cursor.read_text(encoding="utf-8")) if args.cursor else None
        print(json.dumps(evidence_page(args.path, args.provider, cursor, terms=tuple(args.match),
                                       lines=frozenset(args.line), day=args.date, human=args.human),
                         ensure_ascii=False))
    except (OSError, KeyError, ValueError, TypeError) as exc:
        print(f"retro-evidence: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
