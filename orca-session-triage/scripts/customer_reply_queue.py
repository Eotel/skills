#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Persistent queue and completion check for hourly customer reply requests.

Extends `customer-reply-candidates.json` with a `queue` of customer reply items
(`kind == "返信"`). Each non-excluded item requires:
1. An artifact: either a reply draft (`kind: "reply_draft"`, `draft`) or a
   waiting record (`kind: "waiting"`, `reason`, `next_owner`, `interim_report`).
2. A presentation record to Miura (`presentation`: `channel`, `presented_at`,
   and `ref` where required by the channel).

`hourly_read.py`, `stop_check.py`, and this CLI all share `evaluate_document`
so enumeration without artifacts or presentation is judged as `未処理 N 件`.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shlex
import sys
from typing import Any

import hourly_state
import lead_decisions
import retro
import scan_sessions

SCHEMA_VERSION = 2
ARTIFACT_REQUIRED_KINDS = frozenset(("返信",))
PRESENTATION_CHANNELS = frozenset((
    "ask_user_question",
    "report",
    "board_ask",
    "backlog_prepare_report",
))
CHANNELS_REQUIRING_REF = frozenset(("board_ask", "backlog_prepare_report"))
EXCLUDE_ANSWER = re.compile(r"^除外[:：]\s*\S")
REQUEST_STAMP = re.compile(r"(\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2})")
TRAILING_ELAPSED = re.compile(r"（(?:\d+時間)?\d+分）$")
PLACEHOLDER_TEXT = frozenset((
    "", "-", "--", "—", "なし", "無し", "未定", "未作成", "未確認", "不明",
    "tbd", "todo", "n/a", "none", "null", "(なし)", "（なし）",
))
INVALID_NEXT_OWNERS = PLACEHOLDER_TEXT | frozenset(("担当なし", "担当者なし", "未割り当て"))
MAX_PREVIOUS_PRESENTATIONS = 10


@dataclass(frozen=True)
class ItemEvaluation:
    key: str
    kind: str
    status: str  # "processed" | "pending" | "excluded"
    missing: tuple[str, ...]
    artifact_kind: str | None
    presentation_channel: str | None
    excluded_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "status": self.status,
            "missing": list(self.missing),
            "artifact_kind": self.artifact_kind,
            "presentation_channel": self.presentation_channel,
            "excluded_reason": self.excluded_reason,
        }


@dataclass(frozen=True)
class QueueEvaluation:
    items: tuple[ItemEvaluation, ...]

    @property
    def total(self) -> int:
        return len(self.items)

    @property
    def pending(self) -> tuple[ItemEvaluation, ...]:
        return tuple(item for item in self.items if item.status == "pending")

    @property
    def processed(self) -> tuple[ItemEvaluation, ...]:
        return tuple(item for item in self.items if item.status == "processed")

    @property
    def excluded(self) -> tuple[ItemEvaluation, ...]:
        return tuple(item for item in self.items if item.status == "excluded")

    @property
    def is_done(self) -> bool:
        return not self.pending

    def summary(self) -> dict[str, int]:
        return {
            "total": self.total,
            "pending": len(self.pending),
            "processed": len(self.processed),
            "excluded": len(self.excluded),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "done": self.is_done,
            "summary": self.summary(),
            "items": [item.to_dict() for item in self.items],
        }


def base_kind(kind: str) -> str:
    return kind.split("（", 1)[0]


def is_substantive_text(value: object) -> bool:
    if not isinstance(value, str):
        return False
    normalized = " ".join(value.split()).strip().casefold()
    return normalized not in PLACEHOLDER_TEXT


def is_valid_next_owner(value: object) -> bool:
    if not isinstance(value, str):
        return False
    normalized = " ".join(value.split()).strip().casefold()
    return normalized not in INVALID_NEXT_OWNERS


def parse_request_at(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    parsed = scan_sessions.parse_time(value)
    if parsed is not None:
        return parsed
    if match := REQUEST_STAMP.search(value):
        try:
            naive = datetime.strptime(" ".join(match[1].split()), "%Y/%m/%d %H:%M")
            return naive.replace(tzinfo=lead_decisions.JST)
        except ValueError:
            return None
    return None


def request_identity(row: Mapping[str, Any]) -> str:
    request_id = row.get("request_id")
    if isinstance(request_id, str) and request_id.strip():
        return request_id.strip()
    request_at = row.get("request_at")
    if isinstance(request_at, str) and request_at.strip():
        return f"at:{request_at.strip()}"
    request = row.get("request")
    if isinstance(request, str) and request.strip():
        return TRAILING_ELAPSED.sub("", request.strip())
    return ""


def validate_artifact(artifact: object) -> tuple[str | None, list[str]]:
    if not isinstance(artifact, dict):
        return None, ["回答案または確認待ち（理由・次の担当・途中報告案）"]
    kind = artifact.get("kind")
    if kind == "reply_draft":
        if is_substantive_text(artifact.get("draft")):
            return "reply_draft", []
        return "reply_draft", ["回答案"]
    if kind == "waiting":
        missing: list[str] = []
        if not is_substantive_text(artifact.get("reason")):
            missing.append("確認待ちの理由")
        if not is_valid_next_owner(artifact.get("next_owner")):
            missing.append("次の担当")
        if not is_substantive_text(artifact.get("interim_report")):
            missing.append("途中報告案")
        return "waiting", missing
    return None, ["回答案または確認待ち（理由・次の担当・途中報告案）"]


def validate_presentation(
    presentation: object,
    *,
    request_at: datetime | None = None,
    run_started: datetime | None = None,
) -> tuple[str | None, list[str]]:
    if not isinstance(presentation, dict):
        return None, ["三浦さんへの提示記録"]
    channel = presentation.get("channel")
    if not isinstance(channel, str) or channel not in PRESENTATION_CHANNELS:
        return None, ["三浦さんへの提示記録"]
    presented_at = scan_sessions.parse_time(presentation.get("presented_at"))
    if presented_at is None:
        return channel, ["三浦さんへの提示記録"]
    if channel in CHANNELS_REQUIRING_REF and not is_substantive_text(presentation.get("ref")):
        return channel, ["三浦さんへの提示記録（参照 ID）"]
    if request_at is not None and presented_at < request_at:
        return channel, ["最新依頼に対する三浦さんへの提示記録"]
    if run_started is not None and presented_at.timestamp() + 1 < run_started.timestamp():
        return channel, ["この回の三浦さんへの提示記録"]
    return channel, []


def active_exclusion(
    key: str,
    *,
    request_at: datetime | None,
    run_started: datetime | None,
    decisions: Mapping[str, lead_decisions.Decision] | None,
    stored: object = None,
) -> dict[str, str] | None:
    threshold = request_at if request_at is not None else run_started
    if decisions is not None:
        decision = decisions.get(f"customer-reply-exclude:backlog:{key}")
        if decision is None:
            return None
        answer = decision.answer.strip()
        if not EXCLUDE_ANSWER.match(answer):
            return None
        decided_at = scan_sessions.parse_time(decision.decided_at)
        if decided_at is None:
            return None
        if threshold is not None and decided_at < threshold:
            return None
        return {
            "decision": decision.decision,
            "reason": answer,
            "decided_at": decision.decided_at,
        }
    if not isinstance(stored, dict):
        return None
    reason = stored.get("reason")
    decided_raw = stored.get("decided_at")
    if not isinstance(reason, str) or not EXCLUDE_ANSWER.match(reason.strip()) or not isinstance(decided_raw, str):
        return None
    decided_at = scan_sessions.parse_time(decided_raw)
    if decided_at is None:
        return None
    if threshold is not None and decided_at < threshold:
        return None
    return {
        "decision": str(stored.get("decision") or f"customer-reply-exclude:backlog:{key}"),
        "reason": reason.strip(),
        "decided_at": decided_raw,
    }


def _row_to_queue_item(row: Mapping[str, Any], now_iso: str) -> dict[str, Any]:
    request = str(row.get("request") or "-")
    request_at = row.get("request_at")
    if not isinstance(request_at, str) or not request_at.strip():
        parsed = parse_request_at(request)
        request_at = parsed.isoformat() if parsed is not None else ""
    return {
        "key": str(row["key"]),
        "kind": str(row.get("kind") or "返信"),
        "request_id": request_identity({**row, "request_at": request_at}),
        "request_at": request_at,
        "request": request,
        "owner": str(row.get("owner") or "-"),
        "answer": str(row.get("answer") or "-"),
        "status": "pending",
        "artifact": None,
        "presentation": None,
        "previous_presentations": [],
        "excluded": None,
        "first_seen_at": now_iso,
        "updated_at": now_iso,
    }


def queue_items_from_document(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    queue = document.get("queue")
    if isinstance(queue, list):
        return [item for item in queue if isinstance(item, dict) and isinstance(item.get("key"), str)]
    rows = document.get("rows")
    if isinstance(rows, list):
        now_iso = str(document.get("generated_at") or "")
        return [
            _row_to_queue_item(row, now_iso)
            for row in rows
            if isinstance(row, dict)
            and isinstance(row.get("key"), str)
            and base_kind(str(row.get("kind") or "")) in ARTIFACT_REQUIRED_KINDS
        ]
    return []


def evaluate_item(
    item: Mapping[str, Any],
    *,
    decisions: Mapping[str, lead_decisions.Decision] | None = None,
    run_started: datetime | None = None,
) -> ItemEvaluation:
    key = str(item["key"])
    kind = str(item.get("kind") or "返信")
    request_at = parse_request_at(item.get("request_at")) or parse_request_at(item.get("request"))
    excluded = active_exclusion(
        key,
        request_at=request_at,
        run_started=run_started,
        decisions=decisions,
        stored=item.get("excluded"),
    )
    if excluded is not None:
        return ItemEvaluation(
            key=key,
            kind=kind,
            status="excluded",
            missing=(),
            artifact_kind=None,
            presentation_channel=None,
            excluded_reason=excluded["reason"],
        )
    artifact_kind, artifact_missing = validate_artifact(item.get("artifact"))
    channel, presentation_missing = validate_presentation(
        item.get("presentation"),
        request_at=request_at,
        run_started=run_started,
    )
    missing = tuple([*artifact_missing, *presentation_missing])
    return ItemEvaluation(
        key=key,
        kind=kind,
        status="processed" if not missing else "pending",
        missing=missing,
        artifact_kind=artifact_kind,
        presentation_channel=channel,
    )


def evaluate_document(
    document: Mapping[str, Any],
    *,
    decisions: Mapping[str, lead_decisions.Decision] | None = None,
    run_started: datetime | None = None,
) -> QueueEvaluation:
    items = queue_items_from_document(document)
    return QueueEvaluation(
        tuple(evaluate_item(item, decisions=decisions, run_started=run_started) for item in items)
    )


def _carry_previous(
    current: dict[str, Any],
    previous_item: Mapping[str, Any],
    previous_run_dir: str | None,
) -> None:
    prev_id = request_identity(previous_item)
    curr_id = request_identity(current)
    if not prev_id or prev_id != curr_id:
        return
    if isinstance(previous_item.get("first_seen_at"), str) and previous_item["first_seen_at"]:
        current["first_seen_at"] = previous_item["first_seen_at"]
    artifact = previous_item.get("artifact")
    _, missing_artifact = validate_artifact(artifact)
    if isinstance(artifact, dict) and not missing_artifact:
        carried = dict(artifact)
        if previous_run_dir and not carried.get("carried_from"):
            carried["carried_from"] = previous_run_dir
        current["artifact"] = carried
    history: list[dict[str, Any]] = []
    seen_times: set[str] = set()
    raw_history = previous_item.get("previous_presentations")
    if isinstance(raw_history, list):
        for entry in raw_history:
            if isinstance(entry, dict) and isinstance(entry.get("presented_at"), str):
                stamp = entry["presented_at"]
                if stamp not in seen_times:
                    seen_times.add(stamp)
                    history.append(dict(entry))
    prev_presentation = previous_item.get("presentation")
    if isinstance(prev_presentation, dict) and isinstance(prev_presentation.get("presented_at"), str):
        stamp = prev_presentation["presented_at"]
        if stamp not in seen_times:
            seen_times.add(stamp)
            entry = dict(prev_presentation)
            if previous_run_dir and not entry.get("run_dir"):
                entry["run_dir"] = previous_run_dir
            history.append(entry)
    current["previous_presentations"] = history[-MAX_PREVIOUS_PRESENTATIONS:]


def build_document(
    *,
    pane: str | None,
    rows: list[dict[str, str]],
    now: datetime,
    run_dir: str,
    previous: Mapping[str, Any] | None = None,
    decisions: Mapping[str, lead_decisions.Decision] | None = None,
) -> dict[str, Any]:
    now_iso = now.astimezone(timezone.utc).isoformat()
    previous_items: dict[str, dict[str, Any]] = {}
    previous_run_dir: str | None = None
    if isinstance(previous, Mapping):
        raw_dir = previous.get("run_dir")
        previous_run_dir = str(raw_dir) if isinstance(raw_dir, str) and raw_dir else None
        for item in queue_items_from_document(previous):
            previous_items[str(item["key"])] = item
    queue: list[dict[str, Any]] = []
    for row in rows:
        if base_kind(str(row.get("kind") or "")) not in ARTIFACT_REQUIRED_KINDS:
            continue
        item = _row_to_queue_item(row, now_iso)
        if prev := previous_items.get(item["key"]):
            _carry_previous(item, prev, previous_run_dir)
        request_at = parse_request_at(item.get("request_at")) or parse_request_at(item.get("request"))
        item["excluded"] = active_exclusion(
            item["key"],
            request_at=request_at,
            run_started=None,
            decisions=decisions,
            stored=item.get("excluded"),
        )
        evaluation = evaluate_item(item, decisions=decisions)
        item["status"] = evaluation.status
        queue.append(item)
    document: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "pane": pane,
        "generated_at": now_iso,
        "run_dir": run_dir,
        "keys": sorted(row["key"] for row in rows),
        "rows": rows,
        "queue": queue,
    }
    document["summary"] = evaluate_document(document, decisions=decisions).summary()
    return document


def latest_previous_document(root: Path, *, exclude: Path | None = None) -> dict[str, Any] | None:
    resolved_exclude = exclude.resolve() if exclude is not None else None
    for path in sorted(root.glob("*/customer-reply-candidates.json"), reverse=True):
        if path.parent.is_symlink() or not hourly_state.SAVED_READ.fullmatch(path.parent.name):
            continue
        if resolved_exclude is not None and path.parent.resolve() == resolved_exclude:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            if not data.get("run_dir"):
                data["run_dir"] = path.parent.name
            return data
    return None


def load_decisions(decisions_log: Path | None = None) -> dict[str, lead_decisions.Decision]:
    path = (decisions_log or Path(os.environ.get("TRIAGE_LEAD_DECISIONS") or lead_decisions.DEFAULT_LOG)).expanduser()
    try:
        return lead_decisions.latest(lead_decisions.records(path))
    except (OSError, ValueError):
        return {}


def _materialize_queue(document: dict[str, Any], now_iso: str) -> list[dict[str, Any]]:
    if isinstance(document.get("queue"), list):
        return [item for item in document["queue"] if isinstance(item, dict) and isinstance(item.get("key"), str)]
    queue = queue_items_from_document(document)
    for item in queue:
        if not item.get("first_seen_at"):
            item["first_seen_at"] = now_iso
        if not item.get("updated_at"):
            item["updated_at"] = now_iso
    document["queue"] = queue
    return queue


def _refresh_document(
    document: dict[str, Any],
    decisions: Mapping[str, lead_decisions.Decision] | None,
) -> dict[str, Any]:
    document["schema_version"] = SCHEMA_VERSION
    for item in document.get("queue", []):
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            continue
        request_at = parse_request_at(item.get("request_at")) or parse_request_at(item.get("request"))
        item["excluded"] = active_exclusion(
            item["key"],
            request_at=request_at,
            run_started=None,
            decisions=decisions,
            stored=item.get("excluded"),
        )
        item["status"] = evaluate_item(item, decisions=decisions).status
    document["summary"] = evaluate_document(document, decisions=decisions).summary()
    return document


def record_artifact(
    path: Path,
    key: str,
    artifact: dict[str, Any],
    *,
    decisions: Mapping[str, lead_decisions.Decision] | None = None,
    now: datetime | None = None,
    presentation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    _, missing_artifact = validate_artifact(artifact)
    if missing_artifact:
        raise ValueError("成果物が不足しています: " + "・".join(missing_artifact))
    candidate_presentation: dict[str, Any] | None = None
    if presentation is not None:
        candidate_presentation = {**presentation, "presented_at": presentation.get("presented_at") or stamp}
        _, missing_presentation = validate_presentation(candidate_presentation)
        if missing_presentation:
            raise ValueError("提示記録が不正です: " + "・".join(missing_presentation))
    with retro.locked(path.with_suffix(".lock")):
        document = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError(f"キューファイルが JSON オブジェクトではありません: {path}")
        queue = _materialize_queue(document, stamp)
        target = next((item for item in queue if item.get("key") == key), None)
        if target is None:
            raise KeyError(f"{key} は顧客依頼キューにありません")
        stored_artifact = {**artifact, "recorded_at": artifact.get("recorded_at") or stamp}
        target["artifact"] = stored_artifact
        if candidate_presentation is not None:
            request_at = parse_request_at(target.get("request_at")) or parse_request_at(target.get("request"))
            stored_presentation = {
                **candidate_presentation,
                "run_dir": candidate_presentation.get("run_dir") or document.get("run_dir") or path.parent.name,
            }
            _, missing_presentation = validate_presentation(stored_presentation, request_at=request_at)
            if missing_presentation:
                raise ValueError("提示記録が不正です: " + "・".join(missing_presentation))
            target["presentation"] = stored_presentation
        target["updated_at"] = stamp
        _refresh_document(document, decisions)
        retro.atomic_text(path, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
        return document


def record_presentation(
    path: Path,
    keys: list[str],
    presentation: dict[str, Any],
    *,
    decisions: Mapping[str, lead_decisions.Decision] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    if not keys:
        raise ValueError("対象の課題キーを 1 件以上指定してください")
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    candidate = {**presentation, "presented_at": presentation.get("presented_at") or stamp}
    _, missing_presentation = validate_presentation(candidate)
    if missing_presentation:
        raise ValueError("提示記録が不正です: " + "・".join(missing_presentation))
    with retro.locked(path.with_suffix(".lock")):
        document = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError(f"キューファイルが JSON オブジェクトではありません: {path}")
        queue = _materialize_queue(document, stamp)
        by_key = {str(item["key"]): item for item in queue}
        unknown = [key for key in keys if key not in by_key]
        if unknown:
            raise KeyError("顧客依頼キューにない課題キーです: " + "・".join(unknown))
        run_dir = candidate.get("run_dir") or document.get("run_dir") or path.parent.name
        for key in keys:
            target = by_key[key]
            request_at = parse_request_at(target.get("request_at")) or parse_request_at(target.get("request"))
            stored = {**candidate, "run_dir": run_dir}
            _, missing_for_item = validate_presentation(stored, request_at=request_at)
            if missing_for_item:
                raise ValueError(f"{key}: " + "・".join(missing_for_item))
            target["presentation"] = stored
            target["updated_at"] = stamp
        _refresh_document(document, decisions)
        retro.atomic_text(path, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
        return document


def format_pending_message(evaluation: QueueEvaluation, queue_path: Path | None = None) -> str:
    pending = evaluation.pending
    if not pending:
        return (
            f"顧客依頼キュー: 未処理 0 件"
            f"（処理済み {len(evaluation.processed)} 件・除外 {len(evaluation.excluded)} 件）。"
        )
    details = " / ".join(f"{item.key}（不足: {'・'.join(item.missing)}）" for item in pending)
    script = str(Path(__file__).resolve())
    file_arg = f" --file {shlex.quote(str(queue_path))}" if queue_path is not None else ""
    return (
        f"顧客依頼キューに未処理 {len(pending)} 件があります"
        f"（処理済み {len(evaluation.processed)} 件・除外 {len(evaluation.excluded)} 件）。"
        "課題キーの列挙だけでは処理済みになりません。"
        "依頼ごとに回答案（または確認待ちの理由・次の担当・途中報告案）と三浦さんへの提示記録を保存してください。"
        f"未処理: {details}。"
        f"確認: {shlex.quote(script)} check{file_arg}"
    )


def default_queue_file() -> Path:
    return hourly_state.DEFAULT_READS.expanduser() / "current" / "customer-reply-candidates.json"


def _read_text_arg(inline: str | None, file_path: Path | None, label: str) -> str:
    if inline is not None and file_path is not None:
        raise ValueError(f"{label} は文字列とファイルのどちらか一方で指定してください")
    if file_path is not None:
        return file_path.expanduser().read_text(encoding="utf-8")
    return inline or ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    check_p = sub.add_parser("check", help="evaluate the customer reply queue and exit 1 when pending items remain")
    check_p.add_argument("--file", type=Path, default=default_queue_file())
    check_p.add_argument("--decisions", type=Path, help="lead-decisions.jsonl path")
    check_p.add_argument("--run-started", help="ISO 8601 run start time for presentation freshness check")
    check_p.add_argument("--json", action="store_true")

    list_p = sub.add_parser("list", help="list customer reply queue items")
    list_p.add_argument("--file", type=Path, default=default_queue_file())
    list_p.add_argument("--decisions", type=Path, help="lead-decisions.jsonl path")
    list_p.add_argument("--status", choices=("pending", "processed", "excluded"))
    list_p.add_argument("--json", action="store_true")

    rec_p = sub.add_parser("record", help="record a reply draft or waiting artifact for one queue item")
    rec_p.add_argument("--file", type=Path, default=default_queue_file())
    rec_p.add_argument("--decisions", type=Path, help="lead-decisions.jsonl path")
    rec_p.add_argument("--key", required=True)
    rec_p.add_argument("--by", default="hourly-agent")
    rec_p.add_argument("--draft")
    rec_p.add_argument("--draft-file", type=Path)
    rec_p.add_argument("--waiting-reason")
    rec_p.add_argument("--next-owner")
    rec_p.add_argument("--interim-report")
    rec_p.add_argument("--interim-report-file", type=Path)
    rec_p.add_argument("--present-channel", choices=sorted(PRESENTATION_CHANNELS))
    rec_p.add_argument("--present-ref", default="")
    rec_p.add_argument("--present-summary", default="")

    pres_p = sub.add_parser("present", help="record presentation to Miura for one or more queue items")
    pres_p.add_argument("--file", type=Path, default=default_queue_file())
    pres_p.add_argument("--decisions", type=Path, help="lead-decisions.jsonl path")
    pres_p.add_argument("--key", action="append", required=True)
    pres_p.add_argument("--channel", required=True, choices=sorted(PRESENTATION_CHANNELS))
    pres_p.add_argument("--ref", default="")
    pres_p.add_argument("--summary", default="")

    args = parser.parse_args(argv)
    queue_path = args.file.expanduser()
    decisions = load_decisions(args.decisions)

    try:
        if args.command == "check":
            document = json.loads(queue_path.read_text(encoding="utf-8"))
            if not isinstance(document, dict):
                raise ValueError(f"JSON オブジェクトではありません: {queue_path}")
            run_started = scan_sessions.parse_time(args.run_started) if args.run_started else None
            if args.run_started and run_started is None:
                raise ValueError(f"不正な時刻です: {args.run_started}")
            evaluation = evaluate_document(document, decisions=decisions, run_started=run_started)
            if args.json:
                print(json.dumps(evaluation.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(format_pending_message(evaluation, queue_path))
            return 0 if evaluation.is_done else 1

        if args.command == "list":
            document = json.loads(queue_path.read_text(encoding="utf-8"))
            if not isinstance(document, dict):
                raise ValueError(f"JSON オブジェクトではありません: {queue_path}")
            items = queue_items_from_document(document)
            enriched: list[dict[str, Any]] = []
            for item in items:
                ev = evaluate_item(item, decisions=decisions)
                if args.status and ev.status != args.status:
                    continue
                enriched.append({**item, "status": ev.status, "missing": list(ev.missing)})
            if args.json:
                print(json.dumps(enriched, ensure_ascii=False, indent=2))
            else:
                for item in enriched:
                    missing = "・".join(item["missing"]) if item["missing"] else "-"
                    print(f"{item['key']} | {item['status']} | {item.get('request', '-')} | "
                          f"{item.get('owner', '-')} | 不足: {missing}")
            return 0

        if args.command == "record":
            has_draft = args.draft is not None or args.draft_file is not None
            has_waiting = any(value is not None for value in (
                args.waiting_reason, args.next_owner, args.interim_report, args.interim_report_file,
            ))
            if has_draft == has_waiting:
                raise ValueError("回答案（--draft/--draft-file）か確認待ち（--waiting-reason 等）のどちらか一方を指定してください")
            if has_draft:
                draft = _read_text_arg(args.draft, args.draft_file, "--draft")
                artifact: dict[str, Any] = {"kind": "reply_draft", "draft": draft.strip(), "recorded_by": args.by}
            else:
                interim = _read_text_arg(args.interim_report, args.interim_report_file, "--interim-report")
                artifact = {
                    "kind": "waiting",
                    "reason": (args.waiting_reason or "").strip(),
                    "next_owner": (args.next_owner or "").strip(),
                    "interim_report": interim.strip(),
                    "recorded_by": args.by,
                }
            presentation: dict[str, Any] | None = None
            if args.present_channel:
                presentation = {
                    "channel": args.present_channel,
                    "ref": args.present_ref.strip(),
                    "summary": args.present_summary.strip(),
                }
            updated = record_artifact(queue_path, args.key, artifact, decisions=decisions, presentation=presentation)
            evaluation = evaluate_document(updated, decisions=decisions)
            print(format_pending_message(evaluation, queue_path))
            return 0

        if args.command == "present":
            presentation = {
                "channel": args.channel,
                "ref": args.ref.strip(),
                "summary": args.summary.strip(),
            }
            updated = record_presentation(queue_path, args.key, presentation, decisions=decisions)
            evaluation = evaluate_document(updated, decisions=decisions)
            print(format_pending_message(evaluation, queue_path))
            return 0
    except (OSError, ValueError, KeyError) as error:
        print(f"customer_reply_queue: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
