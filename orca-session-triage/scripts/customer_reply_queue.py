#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Persistent queue and completion check for hourly customer reply requests.

Extends `customer-reply-candidates.json` with a `queue` of customer reply items
(`kind == "返信"`). Each non-excluded item requires:
1. An artifact: either a reply draft (`kind: "reply_draft"`, `draft`) or a
   waiting record (`kind: "waiting"`, `reason`, `next_owner`, `interim_report`).
2. A presentation record to Miura (`presentation`: `channel`, `presented_at`,
   matching `artifact_digest`, and `ref` where required by the channel). When
   `channel == "report"`, the Stop hook and `check --report-file` both extract
   the same `顧客への未返信` section and verify that each key's own block
   contains its current artifact content; without report verification, `report`
   items remain pending/unverified.

`hourly_read.py`, `stop_check.py`, and this CLI all share `evaluate_document`
so enumeration without artifacts or presentation is judged as `未処理 N 件`.
`render` prints the opening of the final report: first what waits on Miura (reply
drafts and the inbox asks addressed to Miura), then the items still open, then only
the counts of excluded items and assignee cleanup. `report_layout_problems` holds
the report to that order.

An item is never "done" while the customer has no reply: a complete item is `asking`
(Miura decides) or `tracking` (handed over, waiting for someone's result). When a merge
or a lane's devel report followed the request (`implementation.landings`), the item needs
a reply draft, or a wait that says what devel lacks or that Miura put the reply off after
the change.

`answer` saves Miura's answer to an item (`miura_answer`: `text`,
`answered_at`, `executor`). The answer and the item's `handoff` carry to later
runs until the customer sends a new request; an answered item cannot be saved
as waiting on Miura again. An item that waits on the lead, or is answered with
no executor, needs a `handoff`: the id of an ask to the lead (`--lead-ask`) or
the name of the lane started for it (`--lane`) on `record` or `present`.
`check` also confirms that the ask is in the triage inbox and not withdrawn,
or that the lane exists in Orca.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from typing import Any

import hourly_runtime
import hourly_state
import implementation_evidence
import inbox_read
import lead_decisions
import retro
import scan_sessions

SCHEMA_VERSION = 3
ARTIFACT_REQUIRED_KINDS = frozenset(("返信",))
PRESENTATION_CHANNELS = frozenset((
    "ask_user_question",
    "report",
    "board_ask",
    "backlog_prepare_report",
))
CHANNELS_REQUIRING_REF = frozenset(("board_ask", "backlog_prepare_report"))
DECISION_CHANNELS = frozenset(("board_ask", "ask_user_question"))
DRAFT_CHANNELS = DECISION_CHANNELS | {"backlog_prepare_report"}
EXCLUDE_ANSWER = re.compile(r"^除外[:：]\s*\S")
REQUEST_STAMP = re.compile(r"(\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2})")
TRAILING_ELAPSED = re.compile(r"（(?:\d+時間)?\d+分）$")
RUN_DIR_STAMP = re.compile(r"^(\d{8}T\d{6}Z)(?:-|$)")
BACKLOG_KEY = re.compile(r"(?<![\w-])[A-Z][A-Z0-9_]*-\d+(?![\w-])", re.ASCII)
HEADING_LINE = re.compile(r"^\s*(#{1,6})\s+(.+?)\s*$")
BOLD_HEADING_LINE = re.compile(r"^\s*\*\*([^*]+)\*\*\s*$")
CUSTOMER_REPLY_SUBHEADING = ("未返信", "返信", "担当確認", "期限", "担当なし")
ITEM_KEY_LEAD = re.compile(
    r"^\s*(?:(?:[-*+]|\d+[.)])\s+)?(?:\*\*|`)?([A-Z][A-Z0-9_]*-\d+)(?:\*\*|`)?"
    r"(?=$|[\s:：・、。（(\[【\-—]|$)",
    re.ASCII,
)
BLOCKQUOTE_LINE = re.compile(r"^\s*>")
MARKDOWN_LINE_PREFIX = re.compile(r"^\s*(?:>+\s*|[-*+]\s+|\d+[.)]\s+)?")
PLACEHOLDER_TEXT = frozenset((
    "", "-", "--", "—", "なし", "無し", "未定", "未作成", "未確認", "不明",
    "tbd", "todo", "n/a", "none", "null", "(なし)", "（なし）",
))
INVALID_NEXT_OWNERS = PLACEHOLDER_TEXT | frozenset(("担当なし", "担当者なし", "未割り当て"))
MAX_PREVIOUS_PRESENTATIONS = 10
GENERATED_DRAFT_AUTHOR = "customer-reply-draft"
REPORT_SECTION_HEADING = "## 顧客への未返信"
REPORT_ASKS_HEADING = "## 三浦さんの伺いが要る件"
REPORT_COUNTS_HEADING = "## 件数だけの件"
REPORT_SECTION_WORDS = ("未返信", "三浦さんの伺いが要る件")
ASK_LINE_LIMIT = 160
REPORT_ROW_FIELDS = (("依頼", "request"), ("担当", "owner"), ("記録済みの回答", "answer"))
REPORT_ARTIFACT_FIELDS = {
    "reply_draft": (("回答案", "draft"),),
    "waiting": (("確認待ちの理由", "reason"), ("次の担当", "next_owner"), ("途中報告案", "interim_report"),
                ("devel の状況", "devel_status")),
}
REPORT_GENERATION_DELAY_LABELS = {"failed": "生成の失敗理由", "deferred": "生成の繰越理由"}
REPORT_TEXT_MISSING = "最終報告への"
REPORT_HANDOFF_LABELS = {"lead_ask": "指揮あての ask", "worktree": "起動した担当の作業場"}
MIURA_OWNER = re.compile(r"三浦|miura", re.IGNORECASE)
LEAD_OWNER = re.compile(r"指揮|triage-lead", re.IGNORECASE)
ANSWERED_WAITS_ON_MIURA = "決定済み・実行待ちの依頼の次の担当（三浦さんではなく実行する担当）"
HANDOFF_REQUIRED = "指揮あての ask の ID（--lead-ask）か、起動した担当の作業場名（--lane）"
UNASSIGNED_EXECUTOR = "指揮（実行する担当の割り当て）"
HANDOFF_NOT_FOUND = {
    "lead_ask": "指揮あての ask（{ref}）を受信箱で確認できません",
    "worktree": "起動した担当の作業場（{ref}）を Orca で確認できません",
}
JUDGMENT_REQUIRED = "最新のコメントと実装の状況を読んで作成した回答案か、確認待ちの具体的な理由（自動の定型文は不可）"
LANDED_NEEDS_DRAFT = ("依頼の後の実装（{refs}）に対する回答案。未反映か一部反映なら、確認待ちに "
                      "--devel-status '未反映: <根拠>' か '一部反映: <残り>'、"
                      "実装の後に三浦さんが保留と回答したなら '返信保留: <回答の原文>' を指定してください。"
                      "この依頼と無関係の報告なら --dismiss-landing <報告の ID> <理由> を指定してください")
LANDED_AFTER_DRAFT = "依頼の後の実装（{refs}）を反映した回答案（保存した回答案は実装より前のもの）"
DRAFT_NOT_ASKED = "回答案の伺い（board_ask・ask_user_question・backlog_prepare_report のどれか。報告への記載だけでは伺いになりません）"
DEVEL_STATUS = re.compile(r"^(?:未反映|一部反映)[:：]\s*\S")
REPLY_HELD = re.compile(r"^返信保留[:：]\s*\S")
PRODUCTION_CLAIM = re.compile(
    r"本番(?:環境)?(?:(?:に|へ)も?の?)?反映(?:(?:は|が|を)?完了)?(?:[はがも]?済(?!んでい(?:ない|ません)|んでおりません)|(?:(?:いた|致)?しました|されました|です)(?!ら)|して(?:います|おります))")
HandoffExists = Callable[[str, str], bool]


@dataclass(frozen=True)
class ItemEvaluation:
    key: str
    kind: str
    status: str  # "asking" | "tracking" | "pending" | "excluded"
    missing: tuple[str, ...]
    artifact_kind: str | None
    presentation_channel: str | None
    excluded_reason: str | None = None
    generation_delay_reported: bool = False
    generation_delayed: bool = False
    undecided: bool = False

    @property
    def excused_by_reported_delay(self) -> bool:
        return self.generation_delay_reported and not self.undecided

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
    backlog_ok: bool = True

    @property
    def total(self) -> int:
        return len(self.items)

    @property
    def pending(self) -> tuple[ItemEvaluation, ...]:
        return tuple(item for item in self.items if item.status == "pending")

    @property
    def asking(self) -> tuple[ItemEvaluation, ...]:
        return tuple(item for item in self.items if item.status == "asking")

    @property
    def tracking(self) -> tuple[ItemEvaluation, ...]:
        return tuple(item for item in self.items if item.status == "tracking")

    @property
    def excluded(self) -> tuple[ItemEvaluation, ...]:
        return tuple(item for item in self.items if item.status == "excluded")

    @property
    def is_done(self) -> bool:
        return self.backlog_ok and not self.pending

    @property
    def report_blockers(self) -> tuple[ItemEvaluation, ...]:
        return tuple(item for item in self.pending if not item.excused_by_reported_delay)

    def summary(self) -> dict[str, Any]:
        return {
            "backlog_ok": self.backlog_ok,
            "total": self.total,
            "pending": len(self.pending),
            "asking": len(self.asking),
            "tracking": len(self.tracking),
            "excluded": len(self.excluded),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "done": self.is_done,
            "backlog_ok": self.backlog_ok,
            "summary": self.summary(),
            "items": [item.to_dict() for item in self.items],
        }


def base_kind(kind: str) -> str:
    return kind.split("（", 1)[0]


def section_heading(line: str) -> tuple[int, str] | None:
    if match := HEADING_LINE.match(line):
        return len(match[1]), match[2]
    if match := BOLD_HEADING_LINE.match(line):
        return 7, match[1].strip()
    return None


def starts_report_section(title: str) -> bool:
    return any(word in title for word in REPORT_SECTION_WORDS)


def customer_reply_section(report: str) -> tuple[str, str]:
    """The lines under the 未返信 headings, and a description of that range for the refusal."""
    lines = report.splitlines()
    headings = [section_heading(line) for line in lines]
    if not any(heading and starts_report_section(heading[1]) for heading in headings):
        return report, "最終報告の全文（「未返信」を含む見出しが無いため）"
    sections: list[list[str]] = []
    closed_by: list[str | None] = []
    active_level: int | None = None
    for line, heading in zip(lines, headings):
        if heading is not None and active_level is not None:
            level, title = heading
            inside = (level == 7 and any(word in title for word in CUSTOMER_REPLY_SUBHEADING)
                      if active_level == 7 else level > active_level)
            if not inside:
                active_level = None
                closed_by[-1] = line.strip()
        if active_level is None and heading is not None and starts_report_section(heading[1]):
            active_level = heading[0]
            sections.append([])
            closed_by.append(None)
        if active_level is not None:
            sections[-1].append(line)
    scope = "、".join(f"「{section[0].strip()}」から {len(section)} 行（"
                      + (f"「{end}」の行で終了" if end else "報告の末尾まで") + "）"
                      for section, end in zip(sections, closed_by))
    return "\n".join(line for section in sections for line in section), scope


def extract_key_blocks(section_text: str) -> dict[str, str]:
    """Split a customer-reply section into per-Backlog-key text blocks."""
    buckets: dict[str, list[str]] = {}
    current_key: str | None = None
    for line in section_text.splitlines():
        if not BLOCKQUOTE_LINE.match(line):
            heading = section_heading(line)
            if heading is not None:
                keys_in_heading = list(dict.fromkeys(BACKLOG_KEY.findall(heading[1])))
                if len(keys_in_heading) == 1:
                    current_key = keys_in_heading[0]
                    buckets.setdefault(current_key, []).append(line)
                    continue
                current_key = None
                continue
            if lead := ITEM_KEY_LEAD.match(line):
                keys_on_lead = list(dict.fromkeys(BACKLOG_KEY.findall(line[:lead.end() + 16])))
                if len(keys_on_lead) == 1:
                    current_key = lead[1]
                    buckets.setdefault(current_key, []).append(line)
                    continue
        if current_key is not None:
            buckets.setdefault(current_key, []).append(line)
    return {key: "\n".join(lines) for key, lines in buckets.items()}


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


def parse_request_at_with_precision(value: object) -> tuple[datetime | None, str]:
    if not isinstance(value, str) or not value.strip():
        return None, ""
    parsed = scan_sessions.parse_time(value)
    if parsed is not None:
        return parsed, "second"
    if match := REQUEST_STAMP.search(value):
        try:
            naive = datetime.strptime(" ".join(match[1].split()), "%Y/%m/%d %H:%M")
            return naive.replace(tzinfo=lead_decisions.JST), "minute"
        except ValueError:
            return None, ""
    return None, ""


def parse_request_at(value: object) -> datetime | None:
    parsed, _ = parse_request_at_with_precision(value)
    return parsed


def item_request_time(item: Mapping[str, Any]) -> tuple[datetime | None, str]:
    raw_precision = item.get("request_at_precision")
    precision_hint = raw_precision if isinstance(raw_precision, str) and raw_precision in ("minute", "second") else ""
    parsed, parsed_precision = parse_request_at_with_precision(item.get("request_at"))
    if parsed is not None:
        if precision_hint:
            return parsed, precision_hint
        request_text = item.get("request")
        if (isinstance(request_text, str) and REQUEST_STAMP.search(request_text)
                and parsed.second == 0 and parsed.microsecond == 0):
            return parsed, "minute"
        return parsed, parsed_precision
    parsed, parsed_precision = parse_request_at_with_precision(item.get("request"))
    if parsed is not None:
        return parsed, precision_hint or parsed_precision
    return None, ""


def parse_run_dir_time(run_dir: object) -> datetime | None:
    if not isinstance(run_dir, str) or not run_dir:
        return None
    if match := RUN_DIR_STAMP.match(run_dir):
        try:
            return datetime.strptime(match[1], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def lookup_run_started_for_pane(orca: str, pane: str | None) -> datetime | None:
    if not pane:
        return None
    try:
        own = hourly_runtime.own_run(orca)
        if own and own.get("terminalPaneKey") == pane:
            started_ms = own.get("startedAt") or own.get("scheduledFor")
            if isinstance(started_ms, (int, float)):
                return datetime.fromtimestamp(started_ms / 1000, tz=timezone.utc)
        for automation in hourly_runtime.hourly_automations(orca):
            for run in hourly_runtime.automation_runs(orca, automation):
                if run.get("terminalPaneKey") == pane:
                    started_ms = run.get("startedAt") or run.get("scheduledFor")
                    if isinstance(started_ms, (int, float)):
                        return datetime.fromtimestamp(started_ms / 1000, tz=timezone.utc)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return None
    return None


def effective_run_started(
    document: Mapping[str, Any],
    explicit: datetime | None = None,
    *,
    orca: str | None = None,
) -> datetime | None:
    if explicit is not None:
        return explicit
    source = document.get("run_started_source")
    raw_started = document.get("run_started_at")
    if source == "orca" and isinstance(raw_started, str) and raw_started.strip():
        parsed = scan_sessions.parse_time(raw_started)
        if parsed is not None:
            return parsed
    if orca and source != "orca":
        pane = document.get("pane")
        if isinstance(pane, str) and pane:
            if recovered := lookup_run_started_for_pane(orca, pane):
                return recovered
    for field in ("run_started_at", "generated_at"):
        raw = document.get(field)
        if isinstance(raw, str) and raw.strip():
            parsed = scan_sessions.parse_time(raw)
            if parsed is not None:
                return parsed
    return parse_run_dir_time(document.get("run_dir"))


def sync_run_started(path: Path, run_started: datetime) -> None:
    """Persist a recovered Orca run start time into the queue file when it used a fallback."""
    with suppress(OSError, ValueError):
        target_path = _resolve_existing_queue_path(path)
        with retro.locked(target_path.with_suffix(".lock")):
            document = json.loads(target_path.read_text(encoding="utf-8"))
            if not isinstance(document, dict) or document.get("run_started_source") == "orca":
                return
            document["run_started_at"] = run_started.astimezone(timezone.utc).isoformat()
            document["run_started_source"] = "orca"
            retro.atomic_text(target_path, json.dumps(document, ensure_ascii=False, indent=2) + "\n")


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


def _compact(value: object) -> str:
    return " ".join(str(value or "").split()).strip()


def artifact_digest(artifact: object) -> str | None:
    if not isinstance(artifact, dict):
        return None
    kind = artifact.get("kind")
    if kind == "reply_draft":
        payload: dict[str, str] = {"kind": "reply_draft", "draft": _compact(artifact.get("draft"))}
    elif kind == "waiting":
        payload = {
            "kind": "waiting",
            "reason": _compact(artifact.get("reason")),
            "next_owner": _compact(artifact.get("next_owner")),
            "interim_report": _compact(artifact.get("interim_report")),
        }
        if devel_status := _compact(artifact.get("devel_status")):
            payload["devel_status"] = devel_status
    else:
        return None
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def passed_state_token(read_name: str, document: Mapping[str, Any]) -> str:
    """Stable token binding `customer-reply-passed` to the verified queue artifacts and presentations."""
    items = queue_items_from_document(document)
    if not items and document.get("backlog_ok") is not False:
        return read_name
    fingerprint: list[dict[str, Any]] = []
    for item in sorted(items, key=lambda row: str(row.get("key") or "")):
        raw_presentation = item.get("presentation")
        presentation: dict[str, Any] = raw_presentation if isinstance(raw_presentation, dict) else {}
        raw_excluded = item.get("excluded")
        excluded: dict[str, Any] = raw_excluded if isinstance(raw_excluded, dict) else {}
        fingerprint.append({
            "key": str(item.get("key") or ""),
            "request_id": request_identity(item),
            "artifact_digest": artifact_digest(item.get("artifact")),
            "presentation_channel": presentation.get("channel"),
            "presentation_at": presentation.get("presented_at"),
            "presentation_digest": presentation.get("artifact_digest"),
            "presentation_ref": presentation.get("ref"),
            "excluded_decision": excluded.get("decision"),
            "excluded_at": excluded.get("decided_at"),
            "generation_reason": (item.get("generation") or {}).get("reason"),
            "landings": landings_of(item),
            "miura_answer": miura_answer_of(item),
            "handoff": handoff_of(item),
        })
    raw = json.dumps(
        {"backlog_ok": document.get("backlog_ok") is not False, "items": fingerprint},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return f"{read_name}:{hashlib.sha256(raw).hexdigest()[:16]}"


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


def _normalize_report_for_match(text: str) -> str:
    lines = [MARKDOWN_LINE_PREFIX.sub("", line).strip() for line in text.splitlines()]
    return " ".join(" ".join(line.split()) for line in lines if line)


def _report_contains_text(report_text: str, required_text: object) -> bool:
    if not isinstance(required_text, str) or not required_text.strip():
        return False
    normalized_report = _normalize_report_for_match(report_text)
    required_lines = [
        " ".join(MARKDOWN_LINE_PREFIX.sub("", line).split())
        for line in required_text.splitlines()
    ]
    substantive_lines = [line for line in required_lines if line]
    if not substantive_lines:
        return False
    return all(line in normalized_report for line in substantive_lines)


def lacks_report_text(evaluation: ItemEvaluation) -> bool:
    unreported_delay = evaluation.generation_delayed and not evaluation.generation_delay_reported
    return unreported_delay or any(reason.startswith(REPORT_TEXT_MISSING) for reason in evaluation.missing)


def validate_report_content(key: str, artifact: object, key_blocks: Mapping[str, str]) -> list[str]:
    if not isinstance(artifact, dict):
        return []
    block = key_blocks.get(key, "")
    kind = artifact.get("kind")
    if kind == "reply_draft":
        return [] if _report_contains_text(block, artifact.get("draft")) else [f"{REPORT_TEXT_MISSING}回答案の記載"]
    if kind == "waiting":
        missing: list[str] = []
        if not _report_contains_text(block, artifact.get("reason")):
            missing.append(f"{REPORT_TEXT_MISSING}確認待ちの理由の記載")
        if not _report_contains_text(block, artifact.get("next_owner")):
            missing.append(f"{REPORT_TEXT_MISSING}次の担当の記載")
        if not _report_contains_text(block, artifact.get("interim_report")):
            missing.append(f"{REPORT_TEXT_MISSING}途中報告案の記載")
        return missing
    return []


def _waits_on(artifact: object, owner: re.Pattern[str]) -> bool:
    if not isinstance(artifact, dict) or artifact.get("kind") != "waiting":
        return False
    return bool(owner.search(str(artifact.get("next_owner") or "")))


def _waits_on_miura(artifact: object) -> bool:
    return _waits_on(artifact, MIURA_OWNER)


def miura_answer_of(item: Mapping[str, Any]) -> dict[str, Any] | None:
    answer = item.get("miura_answer")
    return answer if isinstance(answer, dict) and is_substantive_text(answer.get("text")) else None


def handoff_of(item: Mapping[str, Any]) -> tuple[str, str] | None:
    handoff = item.get("handoff")
    if not isinstance(handoff, dict):
        return None
    return next(((kind, str(handoff[kind]).strip()) for kind in REPORT_HANDOFF_LABELS
                 if is_substantive_text(handoff.get(kind))), None)


def owned_after_answer(item: Mapping[str, Any], artifact: dict[str, Any]) -> dict[str, Any]:
    answer = miura_answer_of(item)
    if answer is None or artifact.get("kind") != "waiting":
        return artifact
    if is_valid_next_owner(answer.get("executor")):
        return {**artifact, "next_owner": answer["executor"]}
    return {**artifact, "next_owner": UNASSIGNED_EXECUTOR} if _waits_on_miura(artifact) else artifact


def needs_handoff(item: Mapping[str, Any], artifact: object) -> bool:
    answer = miura_answer_of(item)
    return _waits_on(artifact, LEAD_OWNER) or (answer is not None and not is_valid_next_owner(answer.get("executor")))


def landings_of(item: Mapping[str, Any]) -> list[dict[str, Any]]:
    implementation = item.get("implementation")
    landings = implementation.get("landings") if isinstance(implementation, dict) else None
    dismissed = {row["id"] for row in item.get("dismissed_landings") or []}
    return [row for row in landings if isinstance(row, dict) and not (row.get("id") and row["id"] in dismissed)
            ] if isinstance(landings, list) else []


def landing_name(landing: Mapping[str, Any]) -> str:
    reported = landing.get("source") == "report" and landing.get("id")
    return f"{landing.get('ref')}（報告 {str(landing['id'])[:8]}）" if reported else str(landing.get("ref"))


def dismiss_landings(target: dict[str, Any], dismissals: Iterable[tuple[str, str]], by: str, stamp: str) -> None:
    """Keep lane reports that are not about this request out of its landings, each with the reason."""
    reports = {str(row["id"]): row for row in landings_of(target) if row.get("source") == "report" and row.get("id")}
    for ref, reason in dismissals:
        found = [ident for ident in reports if len(ref) >= 8 and ident.startswith(ref)]
        if len(found) != 1:
            raise ValueError(f"{target['key']}: 対象外にする報告 {ref} が実装の根拠にありません。"
                             f"指定できる報告: {'、'.join(reports) or 'なし'}")
        if not is_substantive_text(reason):
            raise ValueError(f"{target['key']}: 報告 {ref} を対象外にする理由を指定してください")
        target.setdefault("dismissed_landings", []).append(
            {"id": found[0], "reason": reason.strip(), "recorded_by": by, "recorded_at": stamp})


def answered_after(item: Mapping[str, Any], moment: object) -> bool:
    answered = scan_sessions.parse_time((miura_answer_of(item) or {}).get("answered_at"))
    at = scan_sessions.parse_time(moment if isinstance(moment, str) else None)
    return answered is not None and at is not None and answered >= at


def draft_answered(item: Mapping[str, Any], artifact: Mapping[str, Any]) -> bool:
    """Miura answered this draft; an earlier answer is an instruction to write it, not a decision on its words."""
    return answered_after(item, artifact.get("recorded_at"))


def asks_miura(item: Mapping[str, Any]) -> bool:
    artifact = item.get("artifact")
    if _waits_on_miura(artifact):
        return True
    return (isinstance(artifact, dict) and artifact.get("kind") == "reply_draft"
            and not draft_answered(item, artifact))


def reply_missing(item: Mapping[str, Any], artifact: object) -> list[str]:
    """What keeps the item from being answered in this run instead of being put off."""
    landed = landings_of(item)
    refs = "、".join(dict.fromkeys(map(landing_name, landed)))
    if not isinstance(artifact, dict):
        return [LANDED_NEEDS_DRAFT.format(refs=refs)] if landed else []
    if artifact.get("kind") == "waiting":
        status = str(artifact.get("devel_status") or "")
        held = REPLY_HELD.match(status) and all(answered_after(item, row.get("at")) for row in landed)
        if landed and not (DEVEL_STATUS.match(status) or held):
            return [LANDED_NEEDS_DRAFT.format(refs=refs)]
        generated = artifact.get("recorded_by") == GENERATED_DRAFT_AUTHOR
        return [JUDGMENT_REQUIRED] if generated and miura_answer_of(item) is None else []
    answered = draft_answered(item, artifact)
    drafted = scan_sessions.parse_time(artifact.get("recorded_at"))
    states_devel = implementation_evidence.states_landing(str(artifact.get("draft")))
    newer = [landing_name(row) for row in landed if drafted
             and (row.get("source") == "pull_request" or not states_devel)
             and (merged := scan_sessions.parse_time(row.get("at"))) and drafted < merged
             and not (answered and answered_after(item, row.get("at")))]
    return [LANDED_AFTER_DRAFT.format(refs="、".join(newer))] if newer else []


def draft_not_asked(item: Mapping[str, Any], artifact: object, channel: object) -> list[str]:
    if not isinstance(artifact, dict) or artifact.get("kind") != "reply_draft" or draft_answered(item, artifact):
        return []
    return [DRAFT_NOT_ASKED] if channel == "report" else []


def decision_missing(item: Mapping[str, Any], artifact: object, handoff_exists: HandoffExists | None) -> list[str]:
    missing = [ANSWERED_WAITS_ON_MIURA] if miura_answer_of(item) and _waits_on_miura(artifact) else []
    missing += reply_missing(item, artifact)
    if needs_handoff(item, artifact):
        handoff = handoff_of(item)
        if handoff is None:
            missing.append(HANDOFF_REQUIRED)
        elif handoff_exists is not None and not handoff_exists(*handoff):
            missing.append(HANDOFF_NOT_FOUND[handoff[0]].format(ref=handoff[1]))
    return missing


def lead_ask_exists(ref: str) -> bool:
    try:
        entries = inbox_read.inbox_entries(inbox_read.paths()[0])
    except OSError:
        return False
    withdrawn = inbox_read.withdrawal_times(entries)
    return any(item.get("kind") == "ask" and isinstance(item.get("id"), str) and inbox_read.names(item["id"], ref)
               and item["id"] not in withdrawn and not _addressed_to_miura_only(item) for item in entries)


def _addressed_to_miura_only(ask: Mapping[str, Any]) -> bool:
    waits_on = str(ask.get("waits_on") or "")
    return bool(MIURA_OWNER.search(waits_on)) and not LEAD_OWNER.search(waits_on)


def _orca_worktrees(orca: str) -> Iterator[dict[str, Any]]:
    failures = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)
    with suppress(*failures):
        yield from hourly_runtime.worktree_page(orca)["worktrees"]
    environments: list[Any] = []
    with suppress(*failures):
        environments = hourly_runtime.orca_result(orca, "environment", "list")["environments"]
    for environment in environments:
        with suppress(*failures):
            yield from hourly_runtime.worktree_page(orca, environment=environment["name"])["worktrees"]


def worktree_exists(orca: str, name: str) -> bool:
    wanted = name.strip().strip("/")
    for row in _orca_worktrees(orca):
        lane = Path(str(row.get("path") or "")).name
        if lane and wanted in (lane, f"{row.get('repo')}/{lane}"):
            return True
    return False


def live_handoff_lookup(orca: str) -> HandoffExists:
    def exists(kind: str, ref: str) -> bool:
        return lead_ask_exists(ref) if kind == "lead_ask" else worktree_exists(orca, ref)

    return exists


def validate_presentation(
    presentation: object,
    *,
    key: str = "",
    request_at: datetime | None = None,
    run_started: datetime | None = None,
    expected_artifact_digest: str | None = None,
    artifact: object = None,
    key_blocks: Mapping[str, str] | None = None,
    require_report_verification: bool = True,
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
    if channel not in DECISION_CHANNELS and _waits_on_miura(artifact):
        return channel, ["三浦さんの判断待ちはボードの ask か AskUserQuestion で提示してください"]
    if request_at is not None and presented_at < request_at:
        return channel, ["最新依頼に対する三浦さんへの提示記録"]
    if run_started is not None and presented_at.timestamp() + 1 < run_started.timestamp():
        return channel, ["この回の三浦さんへの提示記録"]
    if expected_artifact_digest is not None:
        recorded_digest = presentation.get("artifact_digest")
        if not isinstance(recorded_digest, str) or recorded_digest != expected_artifact_digest:
            return channel, ["更新後の成果物に対する三浦さんへの再提示記録"]
    if channel == "report":
        if key_blocks is None:
            if require_report_verification:
                return channel, ["最終報告本文での提示未確認（--report-file または Stop hook で照合が必要）"]
        else:
            report_missing = validate_report_content(key, artifact, key_blocks)
            if report_missing:
                return channel, report_missing
    return channel, []


def _exclusion_threshold(
    request_at: datetime | None,
    request_precision: str,
    run_started: datetime | None,
) -> datetime | None:
    if request_at is not None:
        # Minute-precision timestamps (e.g. `2026/12/22 09:00` from backlog-watch)
        # cover the entire minute [09:00:00, 09:00:59], so a key-only exclusion
        # must be at or after the next minute boundary to prove it followed the comment.
        if request_precision == "minute":
            return request_at + timedelta(minutes=1)
        return request_at
    return run_started


def active_exclusion(
    key: str,
    *,
    request_id: str = "",
    request_at: datetime | None,
    request_precision: str = "",
    run_started: datetime | None,
    decisions: Mapping[str, lead_decisions.Decision] | None,
    stored: object = None,
) -> dict[str, str] | None:
    threshold = _exclusion_threshold(request_at, request_precision, run_started)
    if decisions is not None:
        if request_id:
            scoped = decisions.get(f"customer-reply-exclude:backlog:{key}::{request_id}")
            if scoped is not None:
                scoped_answer = scoped.answer.strip()
                if EXCLUDE_ANSWER.match(scoped_answer) and scan_sessions.parse_time(scoped.decided_at) is not None:
                    return {
                        "decision": scoped.decision,
                        "reason": scoped_answer,
                        "decided_at": scoped.decided_at,
                    }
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
    decision_key = str(stored.get("decision") or f"customer-reply-exclude:backlog:{key}")
    if not isinstance(reason, str) or not EXCLUDE_ANSWER.match(reason.strip()) or not isinstance(decided_raw, str):
        return None
    decided_at = scan_sessions.parse_time(decided_raw)
    if decided_at is None:
        return None
    if request_id and decision_key == f"customer-reply-exclude:backlog:{key}::{request_id}":
        return {"decision": decision_key, "reason": reason.strip(), "decided_at": decided_raw}
    if threshold is not None and decided_at < threshold:
        return None
    return {
        "decision": decision_key,
        "reason": reason.strip(),
        "decided_at": decided_raw,
    }


def _row_to_queue_item(row: Mapping[str, Any], now_iso: str) -> dict[str, Any]:
    request = str(row.get("request") or "-")
    request_at_dt, precision = item_request_time(row)
    raw_request_at = row.get("request_at")
    request_at = (
        raw_request_at.strip()
        if isinstance(raw_request_at, str) and raw_request_at.strip()
        else (request_at_dt.isoformat() if request_at_dt is not None else "")
    )
    return {
        "key": str(row["key"]),
        "kind": str(row.get("kind") or "返信"),
        "request_id": request_identity({**row, "request_at": request_at}),
        "request_at": request_at,
        "request_at_precision": precision,
        "request": request,
        "owner": str(row.get("owner") or "-"),
        "answer": str(row.get("answer") or "-"),
        "related_prs": row.get("related_prs", []),
        "related_issues": row.get("related_issues", []),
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
    key_blocks: Mapping[str, str] | None = None,
    handoff_exists: HandoffExists | None = None,
    verify_text: bool = False,
) -> ItemEvaluation:
    key = str(item["key"])
    kind = str(item.get("kind") or "返信")
    request_id = request_identity(item)
    request_at, request_precision = item_request_time(item)
    excluded = active_exclusion(
        key,
        request_id=request_id,
        request_at=request_at,
        request_precision=request_precision,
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
    artifact = item.get("artifact")
    artifact_kind, artifact_missing = validate_artifact(artifact)
    expected_digest = artifact_digest(artifact) if not artifact_missing else None
    channel, presentation_missing = validate_presentation(
        item.get("presentation"),
        key=key,
        request_at=request_at,
        run_started=run_started,
        expected_artifact_digest=expected_digest,
        artifact=artifact if not artifact_missing else None,
        key_blocks=key_blocks,
    )
    generation = item.get("generation") or {}
    generation_delayed = generation.get("status") in ("failed", "deferred")
    decision_gaps = [*decision_missing(item, artifact, handoff_exists), *draft_not_asked(item, artifact, channel)]
    if verify_text and key_blocks is not None and channel != "report":
        presentation_missing = [*presentation_missing, *validate_report_content(key, artifact, key_blocks)]
    missing = [*artifact_missing, *presentation_missing, *decision_gaps]
    if generation_delayed and isinstance(artifact, dict) and artifact.get("recorded_by") == GENERATED_DRAFT_AUTHOR:
        missing.append("最新の入力に対する生成・検査")
    generation_delay_reported = (
        generation_delayed
        and key_blocks is not None and _report_contains_text(key_blocks.get(key, ""), generation.get("reason"))
    )
    return ItemEvaluation(
        key=key,
        kind=kind,
        status="pending" if missing else "asking" if asks_miura(item) else "tracking",
        missing=tuple(missing),
        artifact_kind=artifact_kind,
        presentation_channel=channel,
        generation_delay_reported=generation_delay_reported,
        generation_delayed=generation_delayed,
        undecided=bool(decision_gaps) or bool(generation.get("input_digest")),
    )


def evaluate_document(
    document: Mapping[str, Any],
    *,
    decisions: Mapping[str, lead_decisions.Decision] | None = None,
    run_started: datetime | None = None,
    report_text: str | None = None,
    orca: str | None = None,
    handoff_exists: HandoffExists | None = None,
    verify_text: bool = False,
) -> QueueEvaluation:
    backlog_ok = document.get("backlog_ok") is not False
    boundary = effective_run_started(document, run_started, orca=orca)
    key_blocks: dict[str, str] | None = None
    if report_text is not None:
        section, _ = customer_reply_section(report_text)
        key_blocks = extract_key_blocks(section)
    items = queue_items_from_document(document)
    return QueueEvaluation(
        tuple(
            evaluate_item(item, decisions=decisions, run_started=boundary, key_blocks=key_blocks,
                          handoff_exists=handoff_exists, verify_text=verify_text)
            for item in items
        ),
        backlog_ok=backlog_ok,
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
    for field in ("generation", "last_validated", "miura_answer", "handoff", "implementation"):
        if isinstance(previous_item.get(field), dict):
            current[field] = dict(previous_item[field])
    if previous_item.get("dismissed_landings"):
        current["dismissed_landings"] = list(previous_item["dismissed_landings"])
    artifact = previous_item.get("artifact")
    _, missing_artifact = validate_artifact(artifact)
    if isinstance(artifact, dict) and not missing_artifact:
        carried = dict(artifact)
        if not carried.get("digest"):
            carried["digest"] = artifact_digest(carried)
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
    run_started: datetime | None = None,
    run_started_source: str | None = None,
    backlog_ok: bool = True,
) -> dict[str, Any]:
    now_iso = now.astimezone(timezone.utc).isoformat()
    effective_start = run_started or parse_run_dir_time(run_dir) or now
    resolved_source = run_started_source or ("orca" if run_started is not None else "fallback")
    run_started_iso = effective_start.astimezone(timezone.utc).isoformat()
    previous_items: dict[str, dict[str, Any]] = {}
    previous_run_dir: str | None = None
    if isinstance(previous, Mapping) and previous.get("backlog_ok") is not False:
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
        request_at, request_precision = item_request_time(item)
        item["excluded"] = active_exclusion(
            item["key"],
            request_id=request_identity(item),
            request_at=request_at,
            request_precision=request_precision,
            run_started=effective_start,
            decisions=decisions,
            stored=item.get("excluded"),
        )
        evaluation = evaluate_item(item, decisions=decisions, run_started=effective_start)
        item["status"] = evaluation.status
        queue.append(item)
    document: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "asks_first": True,
        "pane": pane,
        "generated_at": now_iso,
        "run_started_at": run_started_iso,
        "run_started_source": resolved_source,
        "run_dir": run_dir,
        "backlog_ok": backlog_ok,
        "keys": sorted(row["key"] for row in rows),
        "rows": rows,
        "queue": queue,
    }
    document["summary"] = evaluate_document(document, decisions=decisions, run_started=effective_start).summary()
    return document


def _results_backlog_failed(directory: Path) -> bool:
    results_path = directory / "results.json"
    if not results_path.is_file():
        return False
    try:
        records = json.loads(results_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(records, list):
        return False
    for record in records:
        if isinstance(record, dict) and record.get("name") == "backlog-watch":
            return record.get("exit_code") != 0
    return False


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
        if not isinstance(data, dict):
            continue
        if data.get("backlog_ok") is False or ("backlog_ok" not in data and _results_backlog_failed(path.parent)):
            continue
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
    *,
    orca: str | None = None,
) -> dict[str, Any]:
    document["schema_version"] = SCHEMA_VERSION
    boundary = effective_run_started(document, orca=orca)
    for item in document.get("queue", []):
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            continue
        request_at, request_precision = item_request_time(item)
        item["excluded"] = active_exclusion(
            item["key"],
            request_id=request_identity(item),
            request_at=request_at,
            request_precision=request_precision,
            run_started=boundary,
            decisions=decisions,
            stored=item.get("excluded"),
        )
        item["status"] = evaluate_item(item, decisions=decisions, run_started=boundary).status
    document["summary"] = evaluate_document(document, decisions=decisions, run_started=boundary).summary()
    return document


def _resolve_existing_queue_path(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"キューファイルが見つかりません: {path}")
    return resolved


def record_artifact(
    path: Path,
    key: str,
    artifact: dict[str, Any],
    *,
    decisions: Mapping[str, lead_decisions.Decision] | None = None,
    now: datetime | None = None,
    presentation: dict[str, Any] | None = None,
    orca: str | None = None,
    handoff: Mapping[str, str] | None = None,
    dismissals: Iterable[tuple[str, str]] = (),
) -> dict[str, Any]:
    target_path = _resolve_existing_queue_path(path)
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    _, missing_artifact = validate_artifact(artifact)
    if missing_artifact:
        raise ValueError("成果物が不足しています: " + "・".join(missing_artifact))
    if (artifact.get("kind") == "reply_draft" and PRODUCTION_CLAIM.search(str(artifact.get("draft")))
            and not is_substantive_text(artifact.get("production_evidence"))):
        raise ValueError("回答案に本番への反映が書かれています。devel への反映の時点では「開発環境に反映しました」と記載してください。"
                         "本番への反映を確認済みなら --production-evidence に確認した記録を指定してください")
    new_digest = artifact_digest(artifact)
    candidate_presentation: dict[str, Any] | None = None
    if presentation is not None:
        candidate_presentation = {
            **presentation,
            "presented_at": presentation.get("presented_at") or stamp,
            "artifact_digest": new_digest,
        }
        _, missing_presentation = validate_presentation(
            candidate_presentation,
            expected_artifact_digest=new_digest,
            artifact=artifact,
            require_report_verification=False,
        )
        if missing_presentation:
            raise ValueError("提示記録が不正です: " + "・".join(missing_presentation))
    with retro.locked(target_path.with_suffix(".lock")):
        document = json.loads(target_path.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError(f"キューファイルが JSON オブジェクトではありません: {target_path}")
        if not document.get("run_dir"):
            document["run_dir"] = target_path.parent.name
        boundary = effective_run_started(document, orca=orca)
        queue = _materialize_queue(document, stamp)
        target = next((item for item in queue if item.get("key") == key), None)
        if target is None:
            raise KeyError(f"{key} は顧客依頼キューにありません")
        dismiss_landings(target, dismissals, str(artifact.get("recorded_by") or ""), stamp)
        _require_decision_fields(target, artifact, handoff, stamp, (candidate_presentation or {}).get("channel"))
        stored_artifact = {
            **artifact,
            "input_digest": (target.get("generation") or {}).get("input_digest", ""),
            "digest": new_digest,
            "recorded_at": artifact.get("recorded_at") or stamp,
        }
        target["artifact"] = stored_artifact
        if candidate_presentation is not None:
            request_at, _ = item_request_time(target)
            stored_presentation = {
                **candidate_presentation,
                "run_dir": candidate_presentation.get("run_dir") or document.get("run_dir") or target_path.parent.name,
            }
            _, missing_presentation = validate_presentation(
                stored_presentation,
                request_at=request_at,
                run_started=boundary,
                expected_artifact_digest=new_digest,
                artifact=stored_artifact,
                require_report_verification=False,
            )
            if missing_presentation:
                raise ValueError("提示記録が不正です: " + "・".join(missing_presentation))
            target["presentation"] = stored_presentation
        else:
            existing_presentation = target.get("presentation")
            if (isinstance(existing_presentation, dict)
                    and existing_presentation.get("artifact_digest") != new_digest):
                target["presentation"] = None
        target["updated_at"] = stamp
        _refresh_document(document, decisions, orca=orca)
        retro.atomic_text(target_path, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
        return document


def _require_decision_fields(
    target: dict[str, Any], artifact: object, handoff: Mapping[str, str] | None, stamp: str, channel: object,
) -> None:
    if handoff is not None:
        target["handoff"] = {**handoff, "recorded_at": stamp}
    missing = [*decision_missing(target, artifact, None), *draft_not_asked(target, artifact, channel)]
    if missing:
        raise ValueError(f"{target['key']}: 不足: " + "・".join(missing))


def record_answer(
    path: Path,
    key: str,
    answer: Mapping[str, str],
    *,
    decisions: Mapping[str, lead_decisions.Decision] | None = None,
    now: datetime | None = None,
    orca: str | None = None,
) -> dict[str, Any]:
    target_path = _resolve_existing_queue_path(path)
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    if not is_substantive_text(answer.get("text")):
        raise ValueError("三浦さんの回答の原文を指定してください")
    answered_at = answer.get("answered_at") or stamp
    answered = scan_sessions.parse_time(answered_at)
    if answered is None:
        raise ValueError(f"不正な時刻です: {answered_at}")
    with retro.locked(target_path.with_suffix(".lock")):
        document = _read_queue_document(target_path)
        queue = _materialize_queue(document, stamp)
        target = next((item for item in queue if item.get("key") == key), None)
        if target is None:
            raise KeyError(f"{key} は顧客依頼キューにありません")
        request_at = item_request_time(target)[0]
        if request_at is not None and answered < request_at:
            raise ValueError(f"{key}: 回答の時刻（{answered_at}）が顧客の依頼より前です。"
                             "新しい依頼への回答を三浦さんに確認してください")
        executor = (answer.get("executor") or "").strip()
        text = answer["text"].strip()
        previous = miura_answer_of(target)
        changed = previous is not None and previous["text"] != text
        target["miura_answer"] = {"text": text, "answered_at": answered_at,
                                  "executor": executor, "recorded_at": stamp}
        artifact = target.get("artifact")
        if changed and ((target.get("last_validated") or {}).get("artifact") or {}).get("kind") == "waiting":
            target.pop("last_validated", None)
        if changed and isinstance(artifact, dict) and artifact.get("kind") == "waiting":
            target.update(artifact=None, presentation=None)
        elif isinstance(artifact, dict) and (settled := owned_after_answer(target, artifact)) != artifact:
            target["artifact"] = {**settled, "recorded_at": stamp}
            target["presentation"] = None
        target["updated_at"] = stamp
        _refresh_document(document, decisions, orca=orca)
        retro.atomic_text(target_path, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
        return document


def record_presentation(
    path: Path,
    keys: list[str],
    presentation: dict[str, Any],
    *,
    decisions: Mapping[str, lead_decisions.Decision] | None = None,
    now: datetime | None = None,
    orca: str | None = None,
    handoff: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    if not keys:
        raise ValueError("対象の課題キーを 1 件以上指定してください")
    target_path = _resolve_existing_queue_path(path)
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    candidate = {**presentation, "presented_at": presentation.get("presented_at") or stamp}
    _, missing_presentation = validate_presentation(candidate, require_report_verification=False)
    if missing_presentation:
        raise ValueError("提示記録が不正です: " + "・".join(missing_presentation))
    with retro.locked(target_path.with_suffix(".lock")):
        document = json.loads(target_path.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError(f"キューファイルが JSON オブジェクトではありません: {target_path}")
        if not document.get("run_dir"):
            document["run_dir"] = target_path.parent.name
        boundary = effective_run_started(document, orca=orca)
        queue = _materialize_queue(document, stamp)
        by_key = {str(item["key"]): item for item in queue}
        unknown = [key for key in keys if key not in by_key]
        if unknown:
            raise KeyError("顧客依頼キューにない課題キーです: " + "・".join(unknown))
        run_dir = candidate.get("run_dir") or document.get("run_dir") or target_path.parent.name
        for key in keys:
            target = by_key[key]
            artifact = target.get("artifact")
            _, missing_artifact = validate_artifact(artifact)
            if missing_artifact:
                raise ValueError(f"{key}: 先に成果物を記録してから提示記録を保存してください（不足: {'・'.join(missing_artifact)}）")
            _require_decision_fields(target, artifact, handoff, stamp, candidate["channel"])
            digest = artifact_digest(artifact)
            request_at, _ = item_request_time(target)
            stored = {**candidate, "run_dir": run_dir, "artifact_digest": digest}
            _, missing_for_item = validate_presentation(
                stored,
                request_at=request_at,
                run_started=boundary,
                expected_artifact_digest=digest,
                artifact=artifact,
                require_report_verification=False,
            )
            if missing_for_item:
                raise ValueError(f"{key}: " + "・".join(missing_for_item))
            target["presentation"] = stored
            target["updated_at"] = stamp
        _refresh_document(document, decisions, orca=orca)
        retro.atomic_text(target_path, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
        return document


def queue_breakdown(evaluation: QueueEvaluation) -> str:
    return (f"三浦さんの伺い {len(evaluation.asking)} 件・結果待ち {len(evaluation.tracking)} 件"
            f"・除外 {len(evaluation.excluded)} 件")


def format_pending_message(evaluation: QueueEvaluation, queue_path: Path | None = None) -> str:
    script = str(Path(__file__).resolve())
    file_arg = f" --file {shlex.quote(str(queue_path))}" if queue_path is not None else ""
    if not evaluation.backlog_ok:
        return (
            "Backlog の取得に失敗したため顧客依頼キューは未確認です。"
            "backlog-watch を再取得してから顧客依頼キューを処理してください。"
            f"確認: {shlex.quote(script)} check{file_arg}"
        )
    pending = evaluation.pending
    breakdown = queue_breakdown(evaluation)
    if not pending:
        return (
            f"顧客依頼キュー: 未処理 0 件（{breakdown}）。"
        )
    details = " / ".join(f"{item.key}（不足: {'・'.join(item.missing)}）" for item in pending)
    return (
        f"顧客依頼キューに未処理 {len(pending)} 件があります"
        f"（{breakdown}）。"
        "課題キーの列挙と指揮への引き継ぎだけでは、この回の処理は完了しません。"
        "依頼ごとに回答案（または確認待ちの理由・次の担当・途中報告案）と三浦さんへの提示記録を保存してください。"
        f"未処理: {details}。"
        f"確認: {shlex.quote(script)} check{file_arg}"
    )


def _report_field_lines(label: str, saved: object) -> list[str]:
    lines = saved.splitlines() if isinstance(saved, str) else []
    if not any(line.strip() for line in lines):
        return []
    if len(lines) == 1:
        return [f"  - {label}: {lines[0].strip()}"]
    return [f"  - {label}:", *(f"    > {line}".rstrip() for line in lines)]


def _document_rows(document: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    raw_rows = document.get("rows")
    return {row["key"]: row for row in (raw_rows if isinstance(raw_rows, list) else [])
            if isinstance(row, dict) and isinstance(row.get("key"), str)}


@dataclass(frozen=True)
class ReportKeys:
    asks: tuple[str, ...]
    open: tuple[str, ...]
    excluded: tuple[str, ...]
    cleanup: tuple[str, ...]

    @property
    def listed(self) -> tuple[str, ...]:
        return (*self.asks, *self.open)

    @property
    def counted(self) -> tuple[str, ...]:
        return (*self.excluded, *self.cleanup)

    @property
    def counts_line(self) -> str:
        return f"除外済み {len(self.excluded)} 件・担当の整理 {len(self.cleanup)} 件"


def report_keys(document: Mapping[str, Any], evaluation: QueueEvaluation) -> ReportKeys:
    items = {str(item["key"]): item for item in queue_items_from_document(document)}
    excluded = tuple(item.key for item in evaluation.excluded)
    asks = tuple(key for key, item in items.items() if key not in excluded and asks_miura(item))
    raw_keys = document.get("keys")
    rows = _document_rows(document)
    others = [key for key in (*rows, *(raw_keys if isinstance(raw_keys, list) else ())) if key not in items]
    due = tuple(dict.fromkeys(key for key in others if base_kind(str(rows.get(key, {}).get("kind"))) == "期限"))
    return ReportKeys(
        asks=asks,
        open=(*(key for key in items if key not in excluded and key not in asks), *due),
        excluded=excluded,
        cleanup=tuple(dict.fromkeys(key for key in others if key not in due)),
    )


def miura_ask_lines(skip: frozenset[str]) -> list[str]:
    """One line per open inbox ask addressed to Miura, except those already shown with a queue item."""
    try:
        entries = inbox_read.inbox_entries(inbox_read.paths()[0])
    except FileNotFoundError:
        return []
    answered = inbox_read.answered_ids(inbox_read.answers_path()) | frozenset(inbox_read.withdrawal_times(entries))
    failed = inbox_read.undelivered_answers(entries, answered)
    lines = []
    for ask in inbox_read.unanswered_asks(entries, answered, failed):
        report = ask.report
        if (not (_addressed_to_miura_only(report) or inbox_read.backlog_confirmation(report))
                or any(inbox_read.names(report["id"], ref) for ref in skip)):
            continue
        asked = [str(question["question"]) for number in ask.open_questions
                 if isinstance(question := inbox_read.questions_of(report)[number - 1], dict) and question.get("question")]
        text = " / ".join(asked) or str(report.get("text") or "-").strip().partition("\n")[0]
        at = ask.at.astimezone(lead_decisions.JST).strftime("%m/%d %H:%M") if ask.at else "-"
        lines.append(f"- 伺い `{report['id'][:8]}` {report.get('worktree') or '-'}（{at}）: {' '.join(text.split())[:ASK_LINE_LIMIT]}")
    return lines


def _item_lines(key: str, item: Mapping[str, Any], summary: Mapping[str, Any]) -> list[str]:
    lines = [f"- **{key}** {summary.get('kind') or ''}".rstrip()]
    for label, field in REPORT_ROW_FIELDS:
        if summary.get(field) != "-":
            lines += _report_field_lines(label, summary.get(field))
    for landing in landings_of(item):
        lines += _report_field_lines("依頼の後の実装", f"{landing_name(landing)} {landing.get('text') or ''}".rstrip())
    if answer := miura_answer_of(item):
        lines += _report_field_lines("三浦さんの回答（決定済み・実行待ち）", answer["text"])
        lines += _report_field_lines("回答の時刻", answer.get("answered_at"))
        lines += _report_field_lines("実行する担当", answer.get("executor"))
    if handoff := handoff_of(item):
        lines += _report_field_lines(REPORT_HANDOFF_LABELS[handoff[0]], handoff[1])
    raw_presentation = item.get("presentation")
    presentation: dict[str, Any] = raw_presentation if isinstance(raw_presentation, dict) else {}
    if presentation.get("channel") in DRAFT_CHANNELS:
        lines += _report_field_lines("伺いの ID", presentation.get("ref"))
    raw_artifact = item.get("artifact")
    artifact: dict[str, Any] = raw_artifact if isinstance(raw_artifact, dict) else {}
    for label, field in REPORT_ARTIFACT_FIELDS.get(str(artifact.get("kind")), ()):
        lines += _report_field_lines(label, artifact.get(field))
    raw_generation = item.get("generation")
    generation: dict[str, Any] = raw_generation if isinstance(raw_generation, dict) else {}
    lines += _report_field_lines("確認事項", generation.get("human_check"))
    if delay_label := REPORT_GENERATION_DELAY_LABELS.get(str(generation.get("status"))):
        lines += _report_field_lines(delay_label, generation.get("reason"))
    return lines


def render_report_section(
    document: Mapping[str, Any],
    *,
    decisions: Mapping[str, lead_decisions.Decision] | None = None,
    orca: str | None = None,
) -> str:
    items = {str(item["key"]): item for item in queue_items_from_document(document)}
    rows = _document_rows(document)
    keys = report_keys(document, evaluate_document(document, decisions=decisions, orca=orca))

    def blocks(names: tuple[str, ...]) -> list[str]:
        return [line for key in names for line in _item_lines(key, items.get(key, {}), rows.get(key, items.get(key, {})))]

    shown = frozenset(str(presentation["ref"]) for key in keys.asks
                      if isinstance(presentation := items[key].get("presentation"), dict) and presentation.get("ref"))
    asks = miura_ask_lines(shown)
    return "\n".join([
        f"{REPORT_ASKS_HEADING}（{len(keys.asks) + len(asks)} 件）", "", *(blocks(keys.asks) + asks or ["なし"]), "",
        f"{REPORT_SECTION_HEADING}（未対応 {len(keys.open)} 件。返信するまで毎回掲載）", "",
        *(blocks(keys.open) or ["なし"]), "",
        REPORT_COUNTS_HEADING, "", keys.counts_line,
    ]) + "\n"


def report_layout_problems(document: Mapping[str, Any], evaluation: QueueEvaluation, report: str) -> list[str]:
    if not document.get("asks_first"):
        return []
    keys = report_keys(document, evaluation)
    lines = report.strip().splitlines()
    first = section_heading(lines[0]) if lines else None
    problems = []
    if first is None or not first[1].startswith(REPORT_ASKS_HEADING.removeprefix("## ")):
        problems.append(f"報告の先頭は「{REPORT_ASKS_HEADING}」の節にしてください。走査の結果などはその後に記載します")
    section, _ = customer_reply_section(report)
    opening = section.partition(REPORT_SECTION_HEADING)[0]
    if misplaced := [key for key in keys.asks if key not in extract_key_blocks(opening)]:
        problems.append(f"冒頭の節に伺いの件がありません: {'、'.join(misplaced)}")
    if mixed := [key for key in keys.open if key in extract_key_blocks(opening)]:
        problems.append(f"未対応の件は「{REPORT_SECTION_HEADING}」の節に記載してください: {'、'.join(mixed)}")
    if listed := [key for key in keys.counted if key in extract_key_blocks(section)]:
        problems.append(f"除外済みと担当の整理の件は件数だけにしてください: {'、'.join(listed)}")
    if keys.counts_line not in report:
        problems.append(f"件数の行「{keys.counts_line}」がありません")
    return problems


def render_command(queue_path: Path) -> str:
    return f"{shlex.quote(str(Path(__file__).resolve()))} render --file {shlex.quote(str(queue_path))}"


def default_queue_file() -> Path:
    return hourly_state.DEFAULT_READS.expanduser() / "current" / "customer-reply-candidates.json"


def decided_answers_in(text: str) -> dict[str, dict[str, Any]]:
    """Find saved answers for the customer requests named in an ask."""
    keys = set(BACKLOG_KEY.findall(text))
    if not keys:
        return {}
    path = default_queue_file()
    try:
        document = _read_queue_document(path)
    except FileNotFoundError:
        document = None
    if document is None or document.get("backlog_ok") is False:
        document = latest_previous_document(path.parent.parent)
    if document is None:
        raise ValueError(f"参照できる顧客依頼キューがありません（{path}）")
    answers = {}
    for item in queue_items_from_document(document):
        key = item["key"]
        if key not in keys or not (answer := miura_answer_of(item)) or asks_miura(item):
            continue
        request_at, _ = item_request_time(item)
        answered_at = scan_sessions.parse_time(answer.get("answered_at"))
        if request_at is not None and answered_at is not None and request_at > answered_at:
            continue
        answers[key] = answer
    return answers


def _read_queue_document(queue_path: Path) -> dict[str, Any]:
    document = json.loads(queue_path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError(f"JSON オブジェクトではありません: {queue_path}")
    if not document.get("run_dir"):
        document["run_dir"] = queue_path.parent.name
    return document


def _read_text_arg(inline: str | None, file_path: Path | None, label: str) -> str:
    if inline is not None and file_path is not None:
        raise ValueError(f"{label} は文字列とファイルのどちらか一方で指定してください")
    if file_path is not None:
        return file_path.expanduser().read_text(encoding="utf-8")
    return inline or ""


def _add_handoff_arguments(command: argparse.ArgumentParser) -> None:
    handoff = command.add_mutually_exclusive_group()
    handoff.add_argument("--lead-ask", help="id of the ask to the lead that hands this item over")
    handoff.add_argument("--lane", help="name of the lane started for this item (repo/worktree or worktree)")


def _handoff_argument(args: argparse.Namespace) -> dict[str, str] | None:
    if args.lead_ask:
        return {"lead_ask": args.lead_ask.strip()}
    if args.lane:
        return {"worktree": args.lane.strip()}
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    default_orca = os.environ.get("ORCA_CLI_COMMAND", "orca")

    check_p = sub.add_parser("check", help="evaluate the customer reply queue and exit 1 when pending items remain")
    check_p.add_argument("--file", type=Path, default=default_queue_file())
    check_p.add_argument("--decisions", type=Path, help="lead-decisions.jsonl path")
    check_p.add_argument("--run-started", help="ISO 8601 run start time for presentation freshness check")
    check_p.add_argument("--report-file", type=Path, help="final report file to verify channel=report presentations")
    check_p.add_argument("--orca", default=default_orca, help="Orca CLI to recover run start time when missing")
    check_p.add_argument("--json", action="store_true")

    list_p = sub.add_parser("list", help="list customer reply queue items")
    list_p.add_argument("--file", type=Path, default=default_queue_file())
    list_p.add_argument("--decisions", type=Path, help="lead-decisions.jsonl path")
    list_p.add_argument("--status", choices=("pending", "asking", "tracking", "excluded"))
    list_p.add_argument("--orca", default=default_orca)
    list_p.add_argument("--json", action="store_true")

    rec_p = sub.add_parser("record", help="record a reply draft or waiting artifact for one queue item")
    rec_p.add_argument("--file", type=Path, default=default_queue_file())
    rec_p.add_argument("--decisions", type=Path, help="lead-decisions.jsonl path")
    rec_p.add_argument("--orca", default=default_orca)
    rec_p.add_argument("--key", required=True)
    rec_p.add_argument("--by", default="hourly-agent")
    rec_p.add_argument("--draft")
    rec_p.add_argument("--draft-file", type=Path)
    rec_p.add_argument("--waiting-reason")
    rec_p.add_argument("--next-owner")
    rec_p.add_argument("--interim-report")
    rec_p.add_argument("--interim-report-file", type=Path)
    rec_p.add_argument("--devel-status", help="'未反映: <根拠>' or '一部反映: <残り>' when something landed after the request, "
                       "or '返信保留: <回答の原文>' when Miura put the reply off after that")
    rec_p.add_argument("--dismiss-landing", nargs=2, action="append", default=[], metavar=("REPORT_ID", "REASON"),
                       help="a lane report listed as something that landed after the request but not about it, and why; "
                       "later runs of the same request leave that report out (repeatable)")
    rec_p.add_argument("--production-evidence", help="the record that confirms a production release the draft states")
    rec_p.add_argument("--present-channel", choices=sorted(PRESENTATION_CHANNELS))
    rec_p.add_argument("--present-ref", default="")
    rec_p.add_argument("--present-summary", default="")
    _add_handoff_arguments(rec_p)

    pres_p = sub.add_parser("present", help="record presentation to Miura for one or more queue items")
    pres_p.add_argument("--file", type=Path, default=default_queue_file())
    pres_p.add_argument("--decisions", type=Path, help="lead-decisions.jsonl path")
    pres_p.add_argument("--orca", default=default_orca)
    pres_p.add_argument("--key", action="append", required=True)
    pres_p.add_argument("--channel", required=True, choices=sorted(PRESENTATION_CHANNELS))
    pres_p.add_argument("--ref", default="")
    pres_p.add_argument("--summary", default="")
    _add_handoff_arguments(pres_p)

    answer_p = sub.add_parser("answer", help="save Miura's answer to one queue item until the customer's next request")
    answer_p.add_argument("--file", type=Path, default=default_queue_file())
    answer_p.add_argument("--decisions", type=Path, help="lead-decisions.jsonl path")
    answer_p.add_argument("--orca", default=default_orca)
    answer_p.add_argument("--key", required=True)
    answer_p.add_argument("--text", help="the answer as Miura wrote it")
    answer_p.add_argument("--text-file", type=Path)
    answer_p.add_argument("--answered-at", required=True,
                          help="ISO 8601 time Miura answered; an answer older than the customer's request is refused")
    answer_p.add_argument("--executor", default="", help="the lane or person who carries the answer out")

    render_p = sub.add_parser(
        "render", help="print the opening sections of the final report with the saved strings of every open item",
    )
    render_p.add_argument("--file", type=Path, default=default_queue_file())
    render_p.add_argument("--decisions", type=Path, help="lead-decisions.jsonl path")
    render_p.add_argument("--orca", default=default_orca)

    args = parser.parse_args(argv)
    decisions = load_decisions(args.decisions)

    try:
        queue_path = _resolve_existing_queue_path(args.file)
        if args.command == "check":
            document = _read_queue_document(queue_path)
            run_started = scan_sessions.parse_time(args.run_started) if args.run_started else None
            if args.run_started and run_started is None:
                raise ValueError(f"不正な時刻です: {args.run_started}")
            report_text = args.report_file.expanduser().read_text(encoding="utf-8") if args.report_file else None
            evaluation = evaluate_document(
                document,
                decisions=decisions,
                run_started=run_started,
                report_text=report_text,
                orca=args.orca,
                handoff_exists=live_handoff_lookup(args.orca),
                verify_text=bool(document.get("asks_first")),
            )
            problems = report_layout_problems(document, evaluation, report_text) if report_text is not None else []
            if args.json:
                print(json.dumps(evaluation.to_dict(), ensure_ascii=False, indent=2))
            else:
                print("\n".join([format_pending_message(evaluation, queue_path), *problems]))
            return 0 if evaluation.is_done and not problems else 1

        if args.command == "list":
            document = _read_queue_document(queue_path)
            boundary = effective_run_started(document, orca=args.orca)
            items = queue_items_from_document(document)
            enriched: list[dict[str, Any]] = []
            for item in items:
                ev = evaluate_item(item, decisions=decisions, run_started=boundary)
                if args.status and ev.status != args.status:
                    continue
                enriched.append({**item, "status": ev.status, "missing": list(ev.missing)})
            if args.json:
                print(json.dumps(enriched, ensure_ascii=False, indent=2))
            else:
                for item in enriched:
                    missing = "・".join(item["missing"]) if item["missing"] else "-"
                    decided = " | 決定済み・実行待ち" if miura_answer_of(item) else ""
                    print(f"{item['key']} | {item['status']} | {item.get('request', '-')} | "
                          f"{item.get('owner', '-')} | 不足: {missing}{decided}")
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
                if args.production_evidence:
                    artifact["production_evidence"] = args.production_evidence.strip()
            else:
                interim = _read_text_arg(args.interim_report, args.interim_report_file, "--interim-report")
                artifact = {
                    "kind": "waiting",
                    "reason": (args.waiting_reason or "").strip(),
                    "next_owner": (args.next_owner or "").strip(),
                    "interim_report": interim.strip(),
                    "recorded_by": args.by,
                }
                if args.devel_status:
                    artifact["devel_status"] = args.devel_status.strip()
            presentation: dict[str, Any] | None = None
            if args.present_channel:
                presentation = {
                    "channel": args.present_channel,
                    "ref": args.present_ref.strip(),
                    "summary": args.present_summary.strip(),
                }
            updated = record_artifact(
                queue_path, args.key, artifact, decisions=decisions, presentation=presentation, orca=args.orca,
                handoff=_handoff_argument(args), dismissals=[(ref, reason) for ref, reason in args.dismiss_landing],
            )
            evaluation = evaluate_document(updated, decisions=decisions, orca=args.orca)
            print(format_pending_message(evaluation, queue_path))
            return 0

        if args.command == "present":
            presentation = {
                "channel": args.channel,
                "ref": args.ref.strip(),
                "summary": args.summary.strip(),
            }
            updated = record_presentation(queue_path, args.key, presentation, decisions=decisions, orca=args.orca,
                                          handoff=_handoff_argument(args))
            evaluation = evaluate_document(updated, decisions=decisions, orca=args.orca)
            print(format_pending_message(evaluation, queue_path))
            return 0

        if args.command == "answer":
            answer = {"text": _read_text_arg(args.text, args.text_file, "--text"),
                      "answered_at": args.answered_at or "", "executor": args.executor}
            updated = record_answer(queue_path, args.key, answer, decisions=decisions, orca=args.orca)
            evaluation = evaluate_document(updated, decisions=decisions, orca=args.orca)
            print(format_pending_message(evaluation, queue_path))
            return 0

        if args.command == "render":
            document = _read_queue_document(queue_path)
            print(render_report_section(document, decisions=decisions, orca=args.orca), end="")
            return 0
    except (OSError, ValueError, KeyError) as error:
        print(f"customer_reply_queue: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
