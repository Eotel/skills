#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Run the hourly triage reads in parallel and keep each result outside terminal output.

Each invocation creates a unique directory under --output-root and ends by printing
the path of its results.json: a JSON array with one record per command, each with
the keys name, command, exit_code, stdout and stderr (the paths of the command's
output files), result (the path of its .json result, or null), error, retry,
compared_to, changes, timing and outcome. A wall-clock gap over 60 seconds is
reported as estimated sleep_seconds. Clock adjustments can also cause a gap.
At startup, reads/current points to the new run and NEXT_OFFSET is recorded. The
lines `<name>: exit N | PATH` report each completed command. A topic check that
compared every record and found differences exits 1; its line reads
`topic-check: 食い違い N 件（読み取りは成功）`, its outcome is `drift`, and it does
not count as a failed read. Failed commands keep
their stdout and stderr; only successful, parseable JSON is published as a .json
result. Cleanup can close previous completed scheduled tabs under its existing
safety checks.
"""

from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import argparse
import json
import math
import os
from pathlib import Path
from queue import SimpleQueue
import re
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import TextIO

import customer_reply_draft
import customer_reply_queue
import implementation_evidence
from harness_github import use_harness_account
import hourly_delivery
import hourly_runtime
import hourly_state
import inbox_read
import json_output
import lead_decisions
import scan_sessions
from bash_timeout import LOAD_LIMIT
from rm_check import TOPIC_FIXER_JSON, legacy_topic_worktree, topic_check_outputs, topic_fixer_record

RECORD_KEYS = ("name", "command", "exit_code", "stdout", "stderr", "result", "error", "retry", "compared_to", "changes",
               "read_at", "next_offset", "gh_warning", "started_at", "finished_at", "elapsed_seconds", "sleep_seconds", "outcome")
TOPIC_SUMMARY = re.compile(r"照合 \d+ 件・食い違い (\d+) 件.*・読めない (\d+) 件")
DEFAULT_READS = Path("~/.cache/orca-session-triage/reads")
SAVED_RESULTS = {
    "open-asks": "list / id・ts・source・waits_on・text",
    "stale-asks": "list / id・state・since・question",
    "pending": "dict / 区分ごとの id・state・since・question",
    "asana99-status": "list / url・github.state・task",
    "customer-reply-candidates": "dict / keys・rows・queue・summary（--key 課題キー で保存内容の全文を表示）",
    "ui-server-waits": "list / key・title・server",
    "tracker-gaps": "dict / gaps の key・state・since・title",
    "project-exceptions": "dict / projects・unmatched",
    "unanswered": "dict / unanswered・settled の decision・answer",
    "requests-needing-owner": "dict / needs_owner・closed_issues の id・opened_at・original",
    "cleanup-ask": "dict / indefinite_retain・unanswered_removal・kept_worktrees",
    "cleanup-result": "dict / status・pid・log（実行中）または exit_code・elapsed_seconds",
}
LOAD_TIMEOUT_FACTOR = 2.5
CLOSE_FINISHED_WATCHDOG = 1800
SUMMARY_BYTES = 20_000
PREVIEW_ROWS = 10
PREVIEW_WIDTH = 200
PREVIEW_BYTES = 5000
COMPARE = ("tracker-gaps", "asana99-status", "backlog-watch", "requests-needing-owner", "project-exceptions",
           "ui-server-waits")
BACKLOG_ITEM = re.compile(r"^(?:(?:返信|返信不要|渡し忘れ|担当確認|判定済み) [A-Z][A-Z0-9_]+-\d+\b|相手に頼んだのに自分が担当 未確認)")
BACKLOG_ELAPSED = re.compile(r" \| (?:\d+時間)?\d+分 \| ")
BACKLOG_PR_ELAPSED = re.compile(
    r"( \| PR [\w.-]+/[\w.-]+#\d+ (?:レビュー待ち|下書き|承認済み|修正依頼|open)) \d+(?:日|時間)(?= →| \||$)")
BACKLOG_CURSOR = Path("~/.cache/orca-briefs/backlog-watch/state.json")
ASANA_PARTIAL = re.compile(r"^Eotel へのレビュー依頼: 未取得", re.MULTILINE)
BACKLOG_READ_FAILURE = re.compile(r"backlog API.{0,30}(?:fail|失敗|取得でき|読み込め)|"
                                 r"failed to read.{0,30}backlog", re.IGNORECASE)
ISSUE_LINK = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)")
GH_READS = {"scan", "backlog-watch", "asana99-status", "topic-check", "requests-needing-owner", "pr-followups",
            "close-finished", "rm-check-batch", "ui-server-waits"}
REPLY_ROW = re.compile(r"^(返信|担当確認) ([A-Z][A-Z0-9_]*-\d+)\b")
BACKLOG_KEY = re.compile(r"^[A-Z][A-Z0-9_]*-\d+$")
CURRENT_DEADLINE = re.compile(r"^期限(?:超過|は今日|間近) (\d{4}-\d{2}-\d{2})\b")
CANDIDATE_KINDS = ("返信", "期限", "担当確認", "担当なし")
ANSWER_SEGMENT = re.compile(r" \| 答え (\d{4}/\d{2}/\d{2} \d{2}:\d{2} .*)$")
REPLY_COMMENT_SEGMENT = re.compile(r" \| (\d{4}/\d{2}/\d{2} \d{2}:\d{2}) .*?(comment-\d+)「.*」 \| ((?:\d+時間)?\d+分)(?: \| (.*))?$")
TIME_ELAPSED_SEGMENT = re.compile(r" \| (\d{4}/\d{2}/\d{2} \d{2}:\d{2})(?: [^|]*)? \| ((?:\d+時間)?\d+分)(?: \| (.*))?$")
STATUS_OWNER_SEGMENT = re.compile(r" \| ([^|]+で自分が担当)(?: \| (.*))?$")
NON_OWNER_PARTS = ("報告 ", "PR ", "issue ", "答え ", "担当へ未送達", "話題を取れなかった")
RELATED_PR = re.compile(r"(?:^| \| )PR ([\w.-]+/[\w.-]+#\d+) (merge 済み|クローズ済み|レビュー待ち|下書き|承認済み|修正依頼|open)")
RELATED_ISSUES = re.compile(r"(?:^| \| )issue ([^|]+)")
CUSTOMER_ANSWER_LIMIT = 60
PENDING_LIMIT = 10


@dataclass(frozen=True)
class ReadTask:
    name: str
    command: list[str]
    json_result: bool = False
    result_file: Path | None = None


def sleep_notice(name: str, seconds: float, elapsed: float, timeout: float) -> str:
    return (f"{name}: スリープ推定時間は合計 {seconds / 60:.1f} 分、"
            f"処理の経過は {elapsed:.1f} 秒、上限は {timeout:g} 秒")


class ReadTimeout(subprocess.TimeoutExpired):
    reported_sleep: float


class ReadProcess(subprocess.CompletedProcess[str]):
    reported_sleep: float = 0


def run_command(command: list[str], *, stdout: TextIO, stderr: TextIO, text: bool,
                timeout: float, env: dict[str, str] | None) -> subprocess.CompletedProcess[str]:
    with subprocess.Popen(command, stdout=stdout, stderr=stderr, text=text, env=env,
                          start_new_session=True) as process:
        try:
            started = time.monotonic()
            wall = time.time_ns() / 1e9
            reported = 0.0
            while True:
                remaining = timeout - (time.monotonic() - started)
                try:
                    completed = ReadProcess(command, process.wait(timeout=min(10, max(0, remaining))))
                    completed.reported_sleep = reported
                    return completed
                except subprocess.TimeoutExpired:
                    elapsed = time.monotonic() - started
                    if elapsed >= timeout:
                        error = ReadTimeout(command, timeout)
                        error.reported_sleep = reported
                        raise error from None
                    gap = time.time_ns() / 1e9 - wall - elapsed
                    if gap - reported > 60:
                        print(sleep_notice(Path(stdout.name).stem, gap, elapsed, timeout), flush=True)
                        reported = gap
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            raise


def read_task(task: ReadTask, directory: Path, timeout: float, *, retry: bool = False) -> dict:
    stem = task.name + (".retry" if retry else "")
    stdout, stderr = directory / (stem + ".stdout"), directory / (stem + ".stderr")
    result = {**dict.fromkeys(RECORD_KEYS), "name": task.name, "command": task.command, "exit_code": 0,
              "stdout": str(stdout), "stderr": str(stderr)}
    started = time.monotonic()
    reported = 0.0
    result["started_at"] = time.time()
    with stdout.open("w", encoding="utf-8") as output, stderr.open("w", encoding="utf-8") as errors:
        try:
            env = {**os.environ, "TOPIC_CHECK_FIXER_JSON": "1"} if task.name == "topic-check" else None
            completed = run_command(task.command, stdout=output, stderr=errors, text=True, timeout=timeout, env=env)
            result["exit_code"] = completed.returncode
            if isinstance(completed, ReadProcess):
                reported = completed.reported_sleep
        except subprocess.TimeoutExpired as error:
            if isinstance(error, ReadTimeout):
                reported = error.reported_sleep
            result.update(exit_code=124, error=str(error))
            errors.write(str(error) + "\n")
        except OSError as error:
            result.update(exit_code=127, error=str(error))
            errors.write(str(error) + "\n")
    if result["exit_code"] == 0 and task.json_result:
        try:
            source = task.result_file or stdout
            value = json.loads(source.read_text(encoding="utf-8"))
            destination = directory / (task.name + ".json")
            json_output.emit(value, destination)
            result["result"] = str(destination)
        except (OSError, ValueError) as error:
            result.update(exit_code=1, error=f"JSON result: {error}")
            with stderr.open("a", encoding="utf-8") as errors:
                errors.write(str(result["error"]) + "\n")
    result["read_at"] = result["finished_at"] = time.time()
    result["elapsed_seconds"] = round(time.monotonic() - started, 3)
    gap = result["finished_at"] - result["started_at"] - result["elapsed_seconds"]
    if gap > 60:
        result["sleep_seconds"] = round(gap, 3)
        if gap - reported > 60:
            print(sleep_notice(stem, gap, result["elapsed_seconds"], timeout), flush=True)
    return result


def backlog_cursor() -> bytes | None:
    try:
        return BACKLOG_CURSOR.expanduser().read_bytes()
    except FileNotFoundError:
        return b""
    except OSError:
        return None


def read_with_retry(task: ReadTask, directory: Path, timeout: float, loaded: bool) -> dict:
    backlog = loaded and task.name == "backlog-watch"
    before = backlog_cursor() if backlog else None
    first = read_task(task, directory, timeout)
    if task.name == "scan" or not loaded or first["exit_code"] != 124:
        return first
    if backlog and (before is None or backlog_cursor() != before):
        first["error"] = "通知カーソルが更新済みか確認できないため、終了コード 124 を維持します"
        return first
    return retry_read(task, directory, timeout, first, "high load timeout")


def retry_read(task: ReadTask, directory: Path, timeout: float, first: dict, reason: str) -> dict:
    if task.result_file and task.result_file.is_file():
        task.result_file.rename(task.result_file.with_suffix(".first-attempt.json"))
    result = read_task(task, directory, timeout, retry=True)
    result["retry"] = {"timeout": timeout, "reason": reason, "exit_code": result["exit_code"],
                       "first_exit_code": first["exit_code"], "first_stdout": first["stdout"],
                       "first_stderr": first["stderr"], "first_error": first["error"],
                       "first_started_at": first["started_at"], "first_finished_at": first["finished_at"],
                       "first_elapsed_seconds": first["elapsed_seconds"], "first_sleep_seconds": first.get("sleep_seconds")}
    return result


def failed_host(result: dict) -> str | None:
    if result["name"] == "scan" and result["exit_code"] == 124 and not result["retry"]:
        return "api.github.com"
    if result["exit_code"] in (None, 0, 124, 127) or result["retry"]:
        return None
    output = "\n".join(Path(result[field]).read_text(encoding="utf-8", errors="replace")
                       for field in ("stderr", "stdout"))
    backlog_host = os.environ.get("BACKLOG_SPACE") or "spindd.backlog.com"
    if re.search(r"error connecting to api\.github\.com\b", output, re.IGNORECASE):
        return "api.github.com"
    if BACKLOG_READ_FAILURE.search(output):
        return backlog_host
    if "URLError" in output and "nodename nor servname" in output:
        if result["name"] == "backlog-watch":
            return backlog_host
        return "app.asana.com" if result["name"] == "asana99-status" else "api.github.com"
    return None


def retry_network(tasks: list[ReadTask], finished: dict[str, dict], directory: Path, timeout: float,
                  backlog_before: bytes | None, reachable: dict[str, bool], emit: Callable[[str], None] = print,
                  gh_warning: str | None = None) -> None:
    for task in tasks:
        first = finished[task.name]
        host = failed_host(first)
        if not host:
            continue
        if task.name == "backlog-watch" and (backlog_before is None or backlog_cursor() != backlog_before):
            first["error"] = "通知カーソルが更新済みか確認できないため、通信エラーを再試行しません"
            continue
        if host not in reachable:
            try:
                with socket.create_connection((host, 443), timeout=5):
                    reachable[host] = True
            except OSError as error:
                emit(f"network: {host}: {error}")
                reachable[host] = False
        if reachable[host]:
            result = retry_read(task, directory, timeout, first, f"network: {host}")
            finished[task.name] = result
            print_completion(result, emit, gh_warning)


def earlier_reads(root: Path) -> list[tuple[Path, dict[str, dict]]]:
    history = []
    for path in root.glob("*/results.json"):
        if path.parent.is_symlink():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, list):
            history.append((path.parent, {item["name"]: item for item in data
                                          if isinstance(item, dict) and item.get("name") in COMPARE
                                          and item.get("exit_code") == 0}))
    return history


def earlier_artifacts(history: list[tuple[Path, dict[str, dict]]], name: str,
                      field: str) -> list[tuple[Path, dict, Path]]:
    candidates = []
    for directory, records in history:
        record = records.get(name, {})
        if not (filename := record.get(field)):
            continue
        artifact = directory / Path(filename).name
        stamp = record.get("read_at")
        if not isinstance(stamp, (float, int)):
            try:
                stamp = (directory / Path(record.get("stdout") or filename).name).stat().st_mtime
            except OSError:
                continue
        candidates.append((stamp, directory, record, artifact))
    return [(directory, record, artifact) for _, directory, record, artifact in
            sorted(candidates, key=lambda item: item[0], reverse=True)]


def comparison_data(path: Path, name: str) -> dict[str, dict | str | int]:
    text = path.read_text(encoding="utf-8")
    if name == "backlog-watch":
        return {BACKLOG_PR_ELAPSED.sub(r"\1", BACKLOG_ELAPSED.sub(" | ", line, count=1)): line
                for line in text.splitlines() if BACKLOG_ITEM.match(line)}
    data = json.loads(text)
    if name == "requests-needing-owner":
        return {row["id"]: row for row in data["needs_owner"]}
    if name == "project-exceptions":
        return {"合計": data["exceptions"], "案件なし": len(data["unmatched"]),
                **{f"{project['name']} {kind}": project["counts"][kind]
                   for project in data["projects"] for kind in ("unfiled", "stale", "mismatch")}}
    rows = data.get("gaps", []) if isinstance(data, dict) else data
    if name in ("tracker-gaps", "ui-server-waits"):
        return {row["key"]: row for row in rows}
    return {str(row.get("url") or row.get("task")): row for row in rows}


def saved_lines(name: str, path: Path) -> Iterator[tuple[str, str, str, str | None, str]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if name == "open-asks":
        for ask in data:
            yield ask["id"], name, ask.get("source") or "-", ask.get("ts"), (
                f"{ask.get('waits_on') or '-'} | {ask.get('text') or ''}")
    elif name == "customer-reply-candidates":
        if isinstance(data.get("rows"), list):
            for row in data["rows"]:
                kind = str(row.get("kind") or "candidate")
                yield row["key"], candidate_base_kind(kind), kind, "-", str(row.get("request") or row["key"])
        else:
            for key in data["keys"]:
                yield key, "keys", "candidate", "-", key
    elif name == "ui-server-waits":
        for item in data:
            yield item["key"], name, "waiting", None, f"{item['server']} | {item['title']}"
    elif name == "tracker-gaps":
        for item in data["gaps"] if isinstance(data, dict) else data:
            state = "ignored" if item.get("ignored") else item.get("state") or "-"
            detail = item.get("title") or item.get("text") or item["key"]
            missing = "・".join(map(str, item.get("missing") or []))
            yield item["key"], name, state, item.get("since"), f"{detail} | {missing or '-'}"
    elif name == "project-exceptions":
        for item in data["projects"]:
            counts = "・".join(f"{key} {count}" for key, count in (item.get("counts") or {}).items())
            yield item["name"], "projects", item.get("status") or "-", data.get("at"), (
                f"{item.get('reason') or '-'} | {counts or '-'}")
        for item in data["unmatched"]:
            yield item["id"], "unmatched", "unmatched", item.get("since"), item.get("title") or item["id"]
    elif name == "unanswered":
        for item in data["unanswered"]:
            asking = "、".join(f"{ask['by']} ({ask['at']})" for ask in item.get("asking") or [])
            yield item["decision"], name, name, item.get("handed_off_at"), asking or "-"
        for item in data["settled"]:
            answer = item["answer"]
            yield item["decision"], "settled", "settled", answer.get("decided_at") or answer.get("ts"), (
                str(answer.get("answer") or answer))
    elif name == "asana99-status":
        for item in data:
            github = item.get("github") or {}
            stamp = github.get("merged_at") or github.get("closed_at") or github.get("approved_at") or github.get("commented_at")
            yield item.get("url") or item["task"], name, github.get("state") or "-", stamp, item["task"]
    elif name == "cleanup-ask":
        for section, items in data.items():
            if not isinstance(items, list):
                continue
            for item in items:
                key = str(item.get("identity") or item.get("path") or item.get("name") or "-")
                stamp = str(item.get("decided_at") or "")
                detail = str(item.get("answer") or item.get("reason") or item.get("keys") or "")
                text = " | ".join(part for part in (str(item.get("name") or ""), str(item.get("path") or ""), detail) if part)
                yield key, section, section, stamp, text or "-"
    else:
        sections = {"stale-asks": data} if name == "stale-asks" else data
        for section, rows in sections.items():
            for item in rows:
                stamp = next((item[k] for k in ("since", "asked_at", "opened_at", "started_at", "promised_at",
                                                "left_at", "sent_at") if item.get(k)), "")
                text = next((item[k] for k in ("question", "original", "task", "text", "final_message", "symptom")
                             if item.get(k)), (item.get("info") or {}).get("text") or "-")
                key = item.get("tool_use_id") or hourly_state.stale_id(item)
                yield key, section, item.get("state") or section, stamp, text


def saved_commands(directory: Path, *, available_only: bool = True) -> str:
    commands = [f'{shape} | "$hourly_read" show {name} --dir "$hourly_dir"'
                for name, shape in SAVED_RESULTS.items() if not available_only or (directory / f"{name}.json").is_file()]
    if not commands:
        return ""
    return "\n".join([f"hourly_read={shlex.quote(str(Path(__file__).resolve()))}",
                      f"hourly_dir={shlex.quote(str(directory))}", *commands])


def has_partial_asana_output(directory: Path, record: dict) -> bool:
    name = record.get("stdout")
    if not name:
        return False
    try:
        return bool(ASANA_PARTIAL.search((directory / Path(name).name).read_text(encoding="utf-8")))
    except OSError:
        return False


def compare_reads(results: list[dict], history: list[tuple[Path, dict[str, dict]]]) -> None:
    for result in results:
        name = result["name"]
        if name not in COMPARE or result["exit_code"] != 0:
            continue
        field = "stdout" if name == "backlog-watch" else "result"
        path = Path(result[field])
        try:
            if name == "asana99-status" and has_partial_asana_output(path.parent, result):
                result["error"] = "比較できません。レビュー依頼の取得が完了していません"
                continue
            current = comparison_data(path, name)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            result["error"] = f"比較データ: {error}"
            continue
        previous = {}
        for directory, record, artifact in earlier_artifacts(history, name, field):
            if name == "asana99-status" and has_partial_asana_output(directory, record):
                continue
            try:
                previous = comparison_data(artifact, name)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
            result["compared_to"] = str(directory)
            break
        new = sorted(current.keys() - previous.keys())
        gone = sorted(previous.keys() - current.keys())
        if name == "tracker-gaps":
            log = Path(os.environ.get("TRIAGE_LEAD_DECISIONS") or lead_decisions.DEFAULT_LOG).expanduser()
            try:
                decisions = lead_decisions.latest(lead_decisions.records(log))
            except (OSError, ValueError) as error:
                result["error"] = f"tracker の決定を確認できません（{error}）"
                decisions = {}
            document = json.loads(path.read_text(encoding="utf-8"))
            document = document if isinstance(document, dict) else {"gaps": document}
            for key, row in current.items():
                decision = decisions.get(f"tracker:{key}")
                if (isinstance(row, dict) and decision
                        and re.match(r"\s*放置(?:[：:。\s]|$)", decision.answer)):
                    row.update(ignored=True, ignore_decision={"answer": decision.answer, "decided_at": decision.decided_at})
            document.update(gaps=list(current.values()), new=[current[key] for key in new],
                            gone=[previous[key] for key in gone])
            json_output.emit(document, path)
        changed = (sorted(key for key in current.keys() & previous.keys() if current[key] != previous[key])
                   if name == "asana99-status" else [])
        if name == "requests-needing-owner":
            document = json.loads(path.read_text(encoding="utf-8"))
            detected_at = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
            for row in document["needs_owner"]:
                source = row.get("source") or {}
                previous_row = previous.get(row["id"])
                earlier = (previous_row.get("source") or {}) if isinstance(previous_row, dict) else {}
                if ((source.get("triage_prs_unverified") or source.get("triage_issue_unverified"))
                        and earlier.get("triage_labels")):
                    source["triage_labels"] = earlier["triage_labels"]
                if labels := source.get("triage_labels"):
                    same_case = earlier.get("triage_labels") == labels
                    source["triage_since"] = (earlier.get("triage_since") if same_case else None) or detected_at
            json_output.emit(document, path)
            result["changes"] = {"new": new, "closed_issues": [item["id"] for item in document["closed_issues"]]}
        elif name == "project-exceptions":
            total, before = current.pop("合計"), previous.pop("合計", None)
            result["changes"] = {"total": total, "previous": before,
                                 "increased": dict(Counter(current) - Counter(previous)) if previous else {}}
        else:
            result["changes"] = {"new": new, "gone": gone, "changed": changed}
        if name == "backlog-watch":
            result["changes"].update(new=[current[key] for key in new], gone=[previous[key] for key in gone])


def print_preview(name: str, lines: list[str], path: Path, emit: Callable[[str], None]) -> None:
    preview = []
    size = 0
    shortened = 0
    for line in lines[:PREVIEW_ROWS]:
        shown = line if len(line) <= PREVIEW_WIDTH else line[:PREVIEW_WIDTH - 1] + "…"
        size += len(shown.encode()) + 1
        if size > PREVIEW_BYTES:
            break
        preview.append(shown)
        shortened += shown != line
    counts = []
    if len(lines) > len(preview):
        counts.append(f"{len(lines) - len(preview)} 行省略")
    if shortened:
        counts.append(f"{shortened} 行を短縮")
    if counts:
        emit(f"{name}: {'、'.join(counts)} | 全件 JSON {path}")
    for line in preview:
        emit(line)


def candidate_base_kind(kind: str) -> str:
    return kind.split("（", 1)[0]


def truncate_text(text: str, limit: int) -> str:
    compact = " ".join(text.split())
    return compact if len(compact) <= limit else compact[:limit - 1] + "…"


def first_owner(tail: str | None) -> str:
    if not tail:
        return "-"
    candidate = tail.split(" | ", 1)[0].strip()
    return candidate if candidate and not candidate.startswith(NON_OWNER_PARTS) else "-"


def backlog_reply_row(kind: str, key: str, line: str) -> dict:
    body = line.removesuffix(" | 担当へ未送達")
    when = ""
    comment_id = ""
    elapsed = ""
    status_note = ""
    tail = ""
    if match := REPLY_COMMENT_SEGMENT.search(body):
        when, comment_id, elapsed, tail = match[1], match[2], match[3], match[4] or ""
    elif match := TIME_ELAPSED_SEGMENT.search(body):
        when, elapsed, tail = match[1], match[2], match[3] or ""
    elif status_match := STATUS_OWNER_SEGMENT.search(body):
        status_note, tail = status_match[1], status_match[2] or ""
    answer = "-"
    if answer_match := ANSWER_SEGMENT.search(tail):
        answer = truncate_text(answer_match[1], CUSTOMER_ANSWER_LIMIT) or "-"
        tail = tail[:answer_match.start()]
    elif tail.startswith("答え "):
        answer = truncate_text(tail.removeprefix("答え "), CUSTOMER_ANSWER_LIMIT) or "-"
        tail = ""
    owner = first_owner(tail)
    if when and elapsed:
        request = f"{when}（{elapsed}）"
    elif when:
        request = when
    elif status_note:
        request = status_note
    else:
        request = "-"
    parsed_at, request_precision = customer_reply_queue.parse_request_at_with_precision(when)
    request_at = parsed_at.isoformat() if parsed_at is not None else ""
    request_id = comment_id or (f"at:{request_at}" if request_at else "")
    return {
        "key": key,
        "kind": kind,
        "request": request,
        "request_id": request_id,
        "request_at": request_at,
        "request_at_precision": request_precision,
        "owner": owner,
        "answer": answer,
        "related_prs": [{"ref": match[1], "state": match[2]} for match in RELATED_PR.finditer(tail)],
        "related_issues": [ref for match in RELATED_ISSUES.finditer(tail)
                           for ref in implementation_evidence.github_refs(match[1])],
    }


def is_unowned_open_backlog_gap(row: object) -> bool:
    if not isinstance(row, dict):
        return False
    if (row.get("kind") != "backlog" or row.get("mine") != 1 or row.get("need") != "対応"
            or row.get("ignored") or row.get("closed_at") or not isinstance(row.get("key"), str)):
        return False
    state = str(row.get("state") or "")
    status = str(row.get("status") or "")
    unstarted = state.split("・", 1)[0] in ("未着手", "未対応") or status == "未対応"
    return unstarted and "書いた workspace なし" in state


def report_customer_replies(reads: dict[str, dict], directory: Path, now: datetime,
                            emit: Callable[[str], None], *,
                            previous_queue: dict | None = None,
                            decisions_log: Path | None = None,
                            run_started: datetime | None = None,
                            prepare_replies: bool = False) -> None:
    rows: dict[str, dict] = {}
    backlog, tracker = reads["backlog-watch"], reads["tracker-gaps"]
    backlog_ok = backlog["exit_code"] == 0
    if backlog_ok:
        for line in Path(backlog["stdout"]).read_text(encoding="utf-8").splitlines():
            if (match := REPLY_ROW.match(line)) and match[2] not in rows:
                rows[match[2]] = backlog_reply_row(match[1], match[2], line)
    if tracker["exit_code"] == 0:
        document = json.loads(Path(tracker["result"]).read_text(encoding="utf-8"))
        gaps = document.get("gaps", []) if isinstance(document, dict) else []
        gap_owners = {row["key"]: str(row["workspace"]) for row in gaps
                      if isinstance(row, dict) and isinstance(row.get("key"), str) and row.get("workspace")}
        today = now.astimezone(lead_decisions.JST).date()
        for row in document.get("backlog_deadlines", []) if isinstance(document, dict) else []:
            due_alerts = [alert for alert in row.get("alerts") or []
                          if (match := CURRENT_DEADLINE.match(alert)) and date.fromisoformat(match[1]) <= today]
            if due_alerts and isinstance(key := row.get("key"), str) and key not in rows:
                owner = str(row.get("workspace") or gap_owners.get(key) or "-")
                rows[key] = {"key": key, "kind": "期限", "request": " / ".join(due_alerts),
                             "owner": owner, "answer": "-"}
        for row in gaps:
            if not is_unowned_open_backlog_gap(row):
                continue
            key = row["key"].removeprefix("backlog:")
            if not BACKLOG_KEY.fullmatch(key) or key in rows:
                continue
            since = scan_sessions.parse_time(row.get("since"))
            if since is not None:
                hours = max(0, int((now - since).total_seconds() // 3600))
                kind = f"担当なし（起票から {hours} 時間）"
                request = f"起票 {since.astimezone(lead_decisions.JST).strftime('%Y/%m/%d %H:%M')}（{hours}時間）"
            else:
                kind = "担当なし"
                request = truncate_text(str(row.get("title") or ""), CUSTOMER_ANSWER_LIMIT) or "-"
            rows[key] = {"key": key, "kind": kind, "request": request,
                         "owner": "担当なし", "answer": "-"}
    ordered = sorted(rows.values(), key=lambda item: (CANDIDATE_KINDS.index(candidate_base_kind(item["kind"])), item["key"]))
    destination = directory / "customer-reply-candidates.json"
    decisions = customer_reply_queue.load_decisions(decisions_log)
    queue_document = customer_reply_queue.build_document(
        pane=os.environ.get("ORCA_PANE_KEY"),
        rows=ordered,
        now=now,
        run_dir=directory.name,
        previous=previous_queue,
        decisions=decisions,
        run_started=run_started,
        backlog_ok=backlog_ok,
    )
    if prepare_replies and backlog_ok:
        outcome = customer_reply_draft.prepare(queue_document, directory)
        counts = "・".join(f"{status} {count}" for status, count in outcome["counts"].items()) or "対象なし"
        emit(f"顧客返信の生成 {counts} | Codex {outcome['codex_calls']} 回 | {directory / 'customer-reply-generation.json'}")
        if outcome.get("record_error"):
            emit(outcome["record_error"])
    evaluation = customer_reply_queue.evaluate_document(queue_document, decisions=decisions)
    queue_document["summary"] = evaluation.summary()
    json_output.emit(queue_document, destination)
    counts = {kind: sum(1 for item in ordered if candidate_base_kind(item["kind"]) == kind) for kind in CANDIDATE_KINDS}
    breakdown = "・".join(f"{kind} {counts[kind]}" for kind in CANDIDATE_KINDS)
    queue_status = (
        f"顧客依頼キュー 未処理 {len(evaluation.pending)} 件"
        f"（{customer_reply_queue.queue_breakdown(evaluation)}）"
        if evaluation.backlog_ok
        else "顧客依頼キュー 未確認（backlog-watch 失敗）"
    )
    report_keys = customer_reply_queue.report_keys(queue_document, evaluation)
    emit(f"顧客の依頼 全 {len(ordered)} 件（{breakdown}）。最終報告は render の出力で始め、"
         f"{len(report_keys.listed)} 件を課題キーごとに、残りを件数（{report_keys.counts_line}）で記載する。"
         f"Stop hook が最終報告と照合する"
         f" | {queue_status}"
         f" | {destination}")
    for item in ordered:
        emit(f"  {item['key']} | {item['kind']} | {item['request']} | {item['owner']} | {item['answer']}")
    if evaluation.pending:
        landed = {item["key"] for item in queue_document["queue"] if customer_reply_queue.landings_of(item)}
        names = [f"{item.key}{'（依頼後の実装あり）' if item.key in landed else ''}"
                 for item in sorted(evaluation.pending, key=lambda item: item.key not in landed)]
        emit(f"  この回に回答案か確認待ちを作成: {'、'.join(names[:PENDING_LIMIT])}"
             f"{f' ほか {len(names) - PENDING_LIMIT} 件' if len(names) > PENDING_LIMIT else ''}"
             " | 不足は customer_reply_queue.py check、入力は customer-reply-inputs/<KEY>.json")


def print_topic_drift(outputs: dict[Path, list[str]], emit: Callable[[str], None]) -> None:
    blocks: dict[str, list[str]] = {}
    fixers: dict[str, tuple[Path, list[str]]] = {}
    summary = ""
    for path, lines in outputs.items():
        url = ""
        for line in lines:
            if line.startswith(TOPIC_FIXER_JSON):
                try:
                    if record := topic_fixer_record(line, path):
                        pr, workspace, commands = record
                        fixers[pr] = (workspace, commands)
                except ValueError as error:
                    print(f"topic-check: {error}", file=sys.stderr)
            elif line.startswith("https://"):
                url = line
                blocks.setdefault(url, [])
            elif line.startswith("照合 "):
                summary = line
                url = ""
            elif url and line.startswith(("  違い: ", "  直す作業場: ", "  直し方: ")):
                blocks[url].append(line)
    for url in dict.fromkeys((*blocks, *fixers)):
        lines = blocks.get(url, [])
        emit(url)
        for line in dict.fromkeys(line for line in lines if not line.startswith("  直し方: ")):
            emit(line)
        if url in fixers and not any(line.startswith("  直す作業場: ") for line in lines):
            emit(f"  直す作業場: {fixers[url][0]}")
        fixes = dict.fromkeys(line for line in lines if line.startswith("  直し方: "))
        if not fixes and url in fixers:
            fixes = dict.fromkeys(f"  直し方: {command}" for command in fixers[url][1])
        for line in fixes:
            emit(line)
    if summary:
        emit(summary)


def print_read(result: dict, now: datetime, emit: Callable[[str], None] = print) -> None:
    name = result["name"]
    if retry := result.get("retry"):
        emit(f"{name}: retry exit {retry['first_exit_code']} → {retry['exit_code']}"
             f" ({retry['reason']}, timeout {retry['timeout']:g}s)")
    if changes := result.get("changes"):
        if name == "requests-needing-owner":
            requests = json.loads(Path(result["result"]).read_text(encoding="utf-8"))
            emit(f"{name}: needs_owner {len(requests['needs_owner'])} | closed_issues {len(requests['closed_issues'])}")
            for request in requests["needs_owner"]:
                source = request.get("source") or {}
                if labels := source.get("triage_labels"):
                    emit(f"  指揮のトリアージ {source['url']} ({', '.join(labels)})")
        emit(f"{name}: compared to {result.get('compared_to') or '前回の成功記録なし'}")
        if name == "project-exceptions":
            before = "" if changes["previous"] is None else f"（前回 {changes['previous']} 件）"
            increased = "・".join(f"{key} +{count}" for key, count in changes["increased"].items())
            emit(f"  最終報告に書く案件の例外: {changes['total']} 件{before}" + (f"、増加 {increased}" if increased else ""))
        elif name == "backlog-watch":
            lines = [f"  {kind}: {row}" for kind, rows in changes.items() for row in rows]
            print_preview(name, lines, Path(result["stdout"]).with_name("results.json"), emit)
        else:
            for kind, rows in changes.items():
                if rows:
                    emit(f"  {kind} {len(rows)}: " + " | ".join(rows))
        if name == "tracker-gaps":
            document = json.loads(Path(result["result"]).read_text(encoding="utf-8"))
            for row in document.get("backlog_deadlines", []):
                for alert in row["alerts"]:
                    emit(f"  {row['key']} {alert}")
    if name == "topic-check":
        display: dict[str, str] = {}
        outputs = {path: path.read_text(encoding="utf-8").splitlines()
                   for path in topic_check_outputs(Path(result["stdout"]).parent)}
        if "--drift" in result.get("command", []):
            print_topic_drift(outputs, emit)
            return
        structured_prs: dict[str, set[Path]] = {}
        structured_paths: dict[str, str] = {}
        for path, lines in outputs.items():
            for line in lines:
                try:
                    record = topic_fixer_record(line, path)
                except ValueError as error:
                    print(f"topic-check: {error}", file=sys.stderr)
                    continue
                if record:
                    pr, workspace, _ = record
                    structured_prs.setdefault(pr, set()).add(workspace)
                    structured_paths.setdefault(str(workspace), f"  直す作業場: {workspace}")
        for lines in outputs.values():
            record_key = ""
            for line in lines:
                if line and not line[0].isspace() and not line.startswith(TOPIC_FIXER_JSON):
                    record_key = line
                if line.lstrip().startswith("直す作業場:"):
                    detail = line.lstrip().removeprefix("直す作業場:").strip()
                    if not detail:
                        display.setdefault(f"unreadable:{record_key}", "  直す作業場: 要確認（担当行が途中で切れています）")
                        continue
                    try:
                        worktree = legacy_topic_worktree(detail, structured_prs.get(record_key, ()))
                    except ValueError:
                        display.setdefault(f"unreadable:{record_key}:{detail}", f"  直す作業場: 要確認（{detail}）")
                        continue
                    display.setdefault(str(worktree) if worktree else detail, line)
        for worktree, label in structured_paths.items():
            display.setdefault(worktree, label)
        for line in display.values():
            emit(line)
    if name == "disk-writes" and result["exit_code"] == 0:
        for line in Path(result["stdout"]).read_text(encoding="utf-8").splitlines():
            emit(line)
    if name == "close-finished" and result.get("stdout"):
        lines = Path(result["stdout"]).read_text(encoding="utf-8").splitlines()
        worktrees = [line for line in lines if ": WORKTREE " in line]
        progress = [line for line in lines if line.startswith("close-finished: ")]
        tabs = [line for line in lines if line not in progress and ": WORKTREE " not in line]
        closed = [line for line in tabs if line.endswith(": CLOSED")]
        removed = [line for line in worktrees if ": WORKTREE REMOVED " in line]
        kept = sum(": WORKTREE KEPT -> " in line for line in worktrees)
        unconfirmed = sum(": WORKTREE UNCONFIRMED -> " in line for line in worktrees)
        emit(f"{name}: 個別に確認したタブ 閉じた {len(closed)} | 残した {len(tabs) - len(closed)}")
        if worktrees:
            emit(f"{name}: 作業場 削除 {len(removed)} | 保持 {kept} | 削除未確認 {unconfirmed}")
        for destination in sorted({line.partition(": WORKTREE LISTED -> ")[2] for line in worktrees} - {""}):
            emit(f"{name}: 7 日より前の回答待ちの一覧 {destination}")
        for line in progress:
            emit(line)
        done = {*closed, *removed}
        print_preview(name, [*closed, *removed, *(line for line in [*tabs, *worktrees] if line not in done)],
                      Path(result["stdout"]), emit)
    if result["exit_code"] != 0 or name not in ("open-asks", "stale-asks", "pr-followups"):
        return
    path = Path(result["result"])
    rows = json.loads(path.read_text(encoding="utf-8"))
    if name == "stale-asks":
        print_preview(name, hourly_state.summary(rows, now).splitlines(), path, emit)
    elif name == "pr-followups":
        emit(f"{name}: 48時間以上更新なし {sum(row['stale'] for row in rows)}件"
             f" | 作業場なし {sum(not row['worktrees'] for row in rows)}件")
        lines = []
        for row in rows:
            status = ["Draft"] if row["draft"] else []
            status.extend(["48時間以上更新なし"] if row["stale"] else [])
            status.extend(["作業場なし"] if not row["worktrees"] else row["worktrees"])
            lines.append(f"  {row['url']} | {' / '.join(status)} | " + " ".join(row["issues"]))
        print_preview(name, lines, path, emit)
    else:
        for row in rows:
            text = " ".join((row.get("text") or "").split())
            status = inbox_read.open_ask_status(row)
            emit(f"{row.get('ts') or '-'} {row.get('source') or '-'} id={row['id']} {text[:160]}"
                 + ("…" if len(text) > 160 else "") + (f" | {status}" if status else ""))


def linked_open_prs() -> dict[str, dict]:
    limit = hourly_state.ISSUE_LIMIT
    assigned, error = hourly_state.gh_json(["search", "issues", "--assignee", "Eotel", "--state", "open",
                                            "--limit", str(limit), "--json", "url"])
    if not isinstance(assigned, list) or len(assigned) >= limit:
        raise ValueError(error or "GitHub issue search did not return a complete result")
    repos: dict[str, set[int]] = {}
    for row in assigned:
        if found := ISSUE_LINK.fullmatch(row.get("url") or ""):
            repos.setdefault(found[1], set()).add(int(found[2]))
    prs: dict[str, dict] = {}
    for repo, refs in repos.items():
        for url, related in hourly_state.issue_open_prs(repo, sorted(refs)).items():
            for pr in related:
                prs.setdefault(pr["url"], {**pr, "issues": set()})["issues"].add(url)
    return prs


def pr_followups(rows: list[dict], now: datetime) -> list[dict]:
    prs = linked_open_prs()
    if not prs:
        return []
    checkouts = [(row, scan_sessions.github_of(row).casefold()) for row in rows]
    followups = []
    for url, pr in prs.items():
        head_repo = ((pr.get("headRepository") or {}).get("nameWithOwner") or "").casefold()
        branch = pr.get("headRefName")
        worktrees = []
        for row, repo in checkouts:
            details = row.get("git") or {}
            if (any((row.get(key) or {}).get("url") == url for key in ("linked_pr", "pr"))
                    or head_repo and repo == head_repo and branch
                    and (details.get("branch") or row.get("branch") or "").removeprefix("refs/heads/") == branch):
                worktrees.append(scan_sessions.row_identity(row))
        updated = scan_sessions.parse_time(pr.get("updatedAt"))
        stale = updated is not None and now - updated >= timedelta(hours=48)
        if stale or not worktrees:
            followups.append({"url": url, "draft": bool(pr.get("isDraft")), "stale": stale,
                              "updated_at": updated.astimezone(lead_decisions.JST).isoformat() if updated else None,
                              "issues": sorted(pr["issues"]), "worktrees": sorted(set(worktrees))})
    return sorted(followups, key=lambda pr: (bool(pr["worktrees"]), pr["updated_at"] or "", pr["url"]))


def topic_drift_count(result: dict) -> int:
    if result["name"] != "topic-check" or result["exit_code"] != 1 or not result.get("stdout"):
        return 0
    output = Path(result["stdout"])
    lines = output.read_text(encoding="utf-8", errors="replace").splitlines() if output.is_file() else []
    summary = TOPIC_SUMMARY.fullmatch(lines[-1]) if lines else None
    return int(summary[1]) if summary and summary[2] == "0" else 0


def read_failed(result: dict) -> bool:
    return result["exit_code"] != 0 and result.get("outcome") != "drift"


def print_completion(result: dict, emit: Callable[[str], None] = print, gh_warning: str | None = None,
                     *, directory: Path | None = None) -> None:
    if result["name"] in GH_READS:
        result["gh_warning"] = gh_warning
    drift = topic_drift_count(result)
    result["outcome"] = "drift" if drift else None
    artifact = result.get("result") or result.get("stdout")
    if artifact and directory and Path(artifact).parent == directory:
        artifact = Path(artifact).name
    details = [str(field) for field in (artifact, result.get("error")) if field]
    if warning := result.get("gh_warning"):
        details.append(warning)
    outcome = (f"食い違い {drift} 件（読み取りは成功）" if drift
               else f"exit {result['exit_code']}" if result["exit_code"] is not None else "skip")
    if result.get("elapsed_seconds") is not None:
        details.append(f"{result['elapsed_seconds']:g}s")
    emit(" | ".join([f"{result['name']}: {outcome}", *details]))


def read_inbox(directory: Path, timeout: float, emit: Callable[[str], None] = print) -> dict:
    task = ReadTask("inbox", [str(Path(__file__).with_name("inbox_read.py")), "read", "--summary"])
    result = read_task(task, directory, timeout)
    if result["exit_code"] == 0:
        lines = Path(result["stdout"]).read_text(encoding="utf-8").splitlines()
        match = re.fullmatch(r"NEXT_OFFSET=(\d+)", lines[-1]) if lines else None
        if match:
            position = int(match[1])
            output = directory / "inbox.json"
            json_output.emit({"pane": os.environ.get("ORCA_PANE_KEY") or "",
                              "inbox": str(inbox_read.paths()[0].resolve()), "next_offset": position}, output)
            result.update(next_offset=position, result=str(output))
            emit(f"NEXT_OFFSET={position}")
        else:
            result.update(exit_code=1, error="NEXT_OFFSET is missing from the inbox read")
    print_completion(result, emit)
    return result


def tasks_for(args: argparse.Namespace, directory: Path) -> list[ReadTask]:
    scripts = Path(__file__).resolve().parent
    tools = args.bin_dir.expanduser()
    state = ["--state-file", str(args.state_file.expanduser())]
    orca = ["--orca", args.orca]
    lead_file = directory / "lead-state.partial.json"
    asks_file = directory / "open-asks.partial.json"
    asana_file = directory / "asana99-status.partial.json"
    waits_file = directory / "ui-server-waits.partial.json"
    return [
        ReadTask("cleanup-hourly-tabs", [str(scripts / "cleanup_hourly_tabs.py"),
                 "--workspace", args.workspace, *state, *orca]),
        ReadTask("lead-state", [str(scripts / "handoff.py"), "lead-state", *state, *orca,
                 "--out", str(lead_file)], True, lead_file),
        ReadTask("open-asks", [str(scripts / "inbox_read.py"), "open-asks", *orca,
                 "--out", str(asks_file)], True, asks_file),
        ReadTask("unanswered", [str(scripts / "lead_decisions.py"), "unanswered", *orca], True),
        ReadTask("pending", [str(scripts / "hourly_state.py"), *state, "pending", *orca], True),
        ReadTask("handoff-last", [str(scripts / "handoff.py"), "last"]),
        ReadTask("scan", [str(scripts / "scan_sessions.py"), *orca, *state,
                 "--review-out", str(directory / "review-queue.json")], True),
        ReadTask("backlog-watch", [str(tools / "backlog-watch")]),
        ReadTask("asana99-status", [str(tools / "asana99_status.py"), str(asana_file), "--diff"], True, asana_file),
        ReadTask("topic-check", [str(tools / "topic"), "check", "--all", "--drift"]),
        ReadTask("tracker-gaps", [str(tools / "project-status"), "--gaps", "--json"], True),
        ReadTask("project-exceptions", [str(tools / "project-status"), "--portfolio", "--json"], True),
        ReadTask("disk-writes", [str(tools / "disk-writes")]),
        ReadTask("ui-server-waits", [str(scripts / "ui_server_waits.py"), "--owner", args.ui_owner,
                 "--out", str(waits_file)], True, waits_file),
    ]


def github_user(directory: Path, timeout: float, emit: Callable[[str], None]) -> tuple[dict, str | None]:
    result = read_task(ReadTask("gh-api-user", ["gh", "api", "user", "--jq", ".login"]),
                       directory, min(timeout, 15))
    login = Path(result["stdout"]).read_text(encoding="utf-8").strip()
    warning = None
    if result["exit_code"] != 0 or not re.fullmatch(r"[a-zA-Z0-9-]+", login):
        warning = "gh の API ユーザーを確認できません"
        result.update(exit_code=result["exit_code"] or 1, error=warning)
    elif login.casefold() != "eotel":
        warning = f"gh の API ユーザーが {login}"
    if warning:
        emit(warning)
    result["gh_warning"] = warning
    return result, warning


TRANSIENT_KEPT_REASONS = (
    "直近に端末出力がある",
    "直近のアクティビティ",
    "実行中のタブがある",
    "作業中・待機中・未解決の入力がある",
    "片付けの時間上限に達した",
    scan_sessions.RUN_LOOKUP_FAILED,
    *scan_sessions.BOARD_CLEANUP_REASONS,
)
RETAIN_CONDITION = re.compile(
    r"まで|次第|たら|れば|なら|完了後|配備後|確認後|反映後|終了後|待ち|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}"
)


def _row_display_label(row: dict) -> str:
    base = Path(str(row.get("path") or "")).name
    repo = str(row.get("repo") or "")
    qualified = f"{repo}/{base}" if repo else base
    return f"{row['environment']}::{qualified}" if row.get("environment") else qualified


def _is_removal_presented_key(key: str) -> bool:
    return key.startswith("remove:")


def cleanup_ask_items(rows: list[dict], close_finished_lines: list[str], *,
                      state_file: Path | None = None) -> dict[str, list[dict[str, str]]]:
    """Collect indefinite retain decisions, unanswered removal asks, and kept worktrees for one batched ask."""
    board_protected = scan_sessions.board_cleanup_by_row(rows, state_file) if state_file is not None else {}
    indefinite_retain: list[dict[str, str]] = []
    unanswered_removal: list[dict[str, str]] = []
    kept_worktrees: list[dict[str, str]] = []
    seen_retain: set[str] = set()
    conditional_retain: set[str] = set()
    seen_unanswered: set[str] = set()
    by_identity: dict[str, dict] = {}
    by_name: dict[str, list[dict]] = {}
    for row in rows:
        identity = scan_sessions.row_identity(row)
        by_identity[identity] = row
        by_name.setdefault(scan_sessions.row_name(row), []).append(row)
        by_name.setdefault(_row_display_label(row), []).append(row)
        if identity in board_protected or row.get("main") or row.get("automation_blocker"):
            continue
        blockers = row.get("cleanup_blockers") or []
        if "指揮の作業場" in blockers:
            continue
        shown = (row.get("verdict") or {}).get("class") or row.get("class")
        label = _row_display_label(row)
        path = str(row.get("path") or "")
        decision = row.get("removal_decision")
        if decision and not decision.get("allows_removal"):
            answer = str(decision.get("answer") or "")
            if not decision.get("after") and not RETAIN_CONDITION.search(answer):
                seen_retain.add(identity)
                indefinite_retain.append({
                    "identity": identity,
                    "name": label,
                    "path": path,
                    "decision_key": str(decision.get("decision") or f"remove:{identity}"),
                    "decided_at": str(decision.get("decided_at") or ""),
                    "answer": truncate_text(answer, 160),
                })
            else:
                conditional_retain.add(identity)
        presented = [b.removeprefix("提示済み・未回答 ") for b in blockers if b.startswith("提示済み・未回答 ")]
        removal_keys = [key for key in presented if _is_removal_presented_key(key)]
        if removal_keys and shown not in ("working", "in_progress"):
            seen_unanswered.add(identity)
            unanswered_removal.append({
                "identity": identity,
                "name": label,
                "path": path,
                "decision_key": f"remove:{identity}",
                "keys": ", ".join(removal_keys),
                "pr": str((row.get("pr") or {}).get("state") or "-"),
            })
    seen_kept: set[str] = set()
    for line in close_finished_lines:
        if ": WORKTREE KEPT -> " not in line:
            continue
        token, _, reason = line.partition(": WORKTREE KEPT -> ")
        if any(reason.startswith(prefix) for prefix in TRANSIENT_KEPT_REASONS):
            continue
        row = by_identity.get(token)
        if row is None:
            candidates = by_name.get(token) or []
            if len(candidates) == 1:
                row = candidates[0]
        if row is not None:
            identity = scan_sessions.row_identity(row)
            if identity in board_protected or row.get("main") or row.get("automation_blocker"):
                continue
            if (identity in seen_retain or identity in conditional_retain
                    or identity in seen_unanswered or identity in seen_kept):
                continue
            seen_kept.add(identity)
            kept_worktrees.append({
                "identity": identity,
                "name": _row_display_label(row),
                "path": str(row.get("path") or ""),
                "decision_key": f"remove:{identity}",
                "reason": truncate_text(reason, 200),
            })
        else:
            fallback_id = f"{token}#{len(kept_worktrees)}"
            kept_worktrees.append({
                "identity": fallback_id,
                "name": token,
                "path": "",
                "decision_key": f"remove:{token}",
                "reason": truncate_text(reason, 200),
            })
    for row in rows:
        identity = scan_sessions.row_identity(row)
        if identity in board_protected or row.get("main") or row.get("automation_blocker"):
            continue
        if (identity in seen_retain or identity in conditional_retain
                or identity in seen_unanswered or identity in seen_kept):
            continue
        blockers = row.get("cleanup_blockers") or []
        if "指揮の作業場" in blockers:
            continue
        if row.get("agents") or any(term.get("agent") for term in row.get("terminals") or []):
            continue
        if not (scan_sessions.done_report_matches_row(row) or scan_sessions.completed_comment(row.get("comment"))):
            continue
        git = row.get("git") or {}
        dirty, unpushed = git.get("dirty"), git.get("unpushed")
        if (isinstance(dirty, int) and dirty > 0) or (isinstance(unpushed, int) and unpushed > 0):
            parts = []
            if isinstance(dirty, int) and dirty > 0:
                parts.append(f"未 commit {dirty} 件")
            if isinstance(unpushed, int) and unpushed > 0:
                parts.append(f"未 push {unpushed} 件")
            seen_kept.add(identity)
            kept_worktrees.append({
                "identity": identity,
                "name": _row_display_label(row),
                "path": str(row.get("path") or ""),
                "decision_key": f"remove:{identity}",
                "reason": "・".join(parts),
            })
    return {
        "indefinite_retain": indefinite_retain,
        "unanswered_removal": unanswered_removal,
        "kept_worktrees": kept_worktrees,
    }


def write_cleanup_ask(rows: list[dict], close_finished_lines: list[str], directory: Path, *,
                      state_file: Path | None = None) -> tuple[int, str]:
    """Write cleanup-ask.json and cleanup-ask.md (numbered questions, recommended first) and return (total, summary)."""
    grouped = cleanup_ask_items(rows, close_finished_lines, state_file=state_file)
    retain = grouped["indefinite_retain"]
    unanswered = grouped["unanswered_removal"]
    kept = grouped["kept_worktrees"]
    total = len(retain) + len(unanswered) + len(kept)
    json_output.emit(grouped, directory / "cleanup-ask.json")
    destination = directory / "cleanup-ask.md"
    lines = ["# 残存作業場の片付け確認（1 回の ask で三浦さんへ伺う一覧）", ""]
    q_num = 0
    if retain:
        q_num += 1
        lines.extend([
            f"## 問 {q_num}. 期限の無い「残す」の判断がある作業場（{len(retain)} 件）について、削除してよい作業場を指定してください",
            "- 1. 推奨: 役目を終えた作業場だけ番号・名前で削除承認を記録する（残すものは見直し期限を付ける）",
            "- 2. すべて引き続き残す（見直し期限を指定）",
            "",
        ])
        for index, item in enumerate(retain, 1):
            lines.append(f"- {index}. `{item['name']}` ({item['path']} / `{item['decision_key']}` / {item['decided_at'][:10]}): {item['answer']}")
        lines.append("")
    if unanswered:
        q_num += 1
        lines.extend([
            f"## 問 {q_num}. 未回答のまま残っている削除の伺い（{len(unanswered)} 件）について、作業場ごとの可否を決めてください",
            "- 1. 推奨: 削除してよい作業場を番号・名前で承認する（残すものは理由または期限を指定）",
            "- 2. 引き続き保留し、個別に確認する",
            "",
        ])
        for index, item in enumerate(unanswered, 1):
            lines.append(f"- {index}. `{item['name']}` ({item['path']} / `{item['decision_key']}` / PR: {item['pr']} / {item['keys']})")
        lines.append("")
    if kept:
        q_num += 1
        lines.extend([
            f"## 問 {q_num}. 自動片付けの条件に合わずに残った作業場（{len(kept)} 件）をどう扱いますか？",
            "- 1. 推奨: `local-deps/` の子 worktree のみの作業場は `--detach-nested` で片付け、未 commit・未 push や判断が要るファイルのある作業場だけ個別に確認する",
            "- 2. すべていったん残し、必要なものだけ後で個別に対応する",
            "",
        ])
        for index, item in enumerate(kept, 1):
            path_part = f" ({item['path']})" if item["path"] else ""
            lines.append(f"- {index}. `{item['name']}`{path_part}: {item['reason']}")
        lines.append("")
    if total == 0:
        lines.append("三浦さんへの確認が必要な残存作業場はありません。")
    destination.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    summary_line = (f"close-finished: 三浦さんへ伺う残存作業場 {total} 件"
                    f"（期限なし残す {len(retain)}・未回答の削除伺い {len(unanswered)}・条件外の残存 {len(kept)}）"
                    f" | {destination}")
    return total, summary_line


WORKSPACES = Path("~/orca/workspaces")


def workspace_counts(rows: list[dict], workspaces: Path) -> str:
    """Orca's list beside the checkouts on disk: a worktree made with `git worktree add` is only on disk."""
    listed = {Path(row["path"]).resolve() for row in rows if not row.get("environment") and not row.get("main")}
    folders = {marker.parent.resolve() for marker in workspaces.expanduser().glob("*/*/.git")}
    return (f"close-finished: 作業場 Orca の一覧 {len(listed)} 件 | {workspaces} のフォルダ {len(folders)} 件"
            f"（一覧に無いフォルダ {len(folders - listed)} 件、片付けの対象外）")


def after_scan(args: argparse.Namespace, directory: Path, source: Path, timeout: float, loaded: bool,
               reachable: dict[str, bool], emit: Callable[[str], None], gh_warning: str | None) -> list[dict]:
    stale_file = directory / "stale-asks.partial.json"
    command = [str(Path(__file__).with_name("hourly_state.py")), "--state-file", str(args.state_file.expanduser())]
    common = ["--from", str(source), "--orca", args.orca]
    tasks = [
        ReadTask("stale-asks", [*command, "stale-asks", *common, "--out", str(stale_file)], True, stale_file),
        ReadTask("requests-needing-owner", [*command, "requests-needing-owner", *common], True),
        ReadTask("pr-followups", [str(Path(__file__)), "--scan-prs", str(source)], True),
    ]
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        finished = {}
        for future in as_completed(
                pool.submit(read_with_retry, task, directory, timeout, loaded)
                for task in tasks):
            result = future.result()
            print_completion(result, emit, gh_warning)
            finished[result["name"]] = result
    retry_network(tasks, finished, directory, timeout, None, reachable, emit, gh_warning)
    if finished["stale-asks"]["exit_code"] == 0:
        stale_source = Path(finished["stale-asks"]["result"])
        stale_rows = json.loads(stale_source.read_text(encoding="utf-8"))
        emit(hourly_state.waiting_list(stale_rows, directory / "waiting-list.md"))
    return [finished[task.name] for task in tasks]


def cleanup_task(args: argparse.Namespace, source: Path) -> ReadTask:
    return ReadTask("close-finished", [str(Path(__file__).with_name("scan_sessions.py")),
                    "--from", str(source), "--orca", args.orca, "--state-file",
                    str(args.state_file.expanduser()), "--close-finished"])


def cleanup_reference(args: argparse.Namespace, source: Path, directory: Path) -> dict:
    task = cleanup_task(args, source)
    return {**dict.fromkeys(RECORD_KEYS), "name": task.name, "command": task.command,
            "result": str(directory / "cleanup-result.json")}


def run_cleanup(args: argparse.Namespace, source: Path, directory: Path) -> int:
    result = read_task(cleanup_task(args, source), directory, CLOSE_FINISHED_WATCHDOG)
    try:
        print_completion(result)
        print_read(result, datetime.now(timezone.utc))
        lines = Path(result["stdout"]).read_text(encoding="utf-8").splitlines()
        if any(line.startswith(scan_sessions.CLEANUP_BUSY) for line in lines):
            result["status"] = "skipped"
        else:
            rows = scan_sessions.saved_rows(str(source))
            _, summary = write_cleanup_ask(rows, lines, directory, state_file=args.state_file.expanduser())
            print(summary)
            print(workspace_counts(rows, WORKSPACES))
    except Exception as error:
        result.update(exit_code=1, error=str(error))
        print(f"cleanup-ask: {error}", file=sys.stderr)
    json_output.emit(result, directory / "cleanup-result.json")
    return result["exit_code"]


def start_cleanup(args: argparse.Namespace, source: Path, directory: Path) -> subprocess.Popen[bytes] | None:
    command = [sys.executable, str(Path(__file__).resolve()), "--cleanup-from", str(source), str(directory),
               "--state-file", str(args.state_file.expanduser()), "--orca", args.orca]
    try:
        with (directory / "cleanup-summary.log").open("w", encoding="utf-8") as output:
            worker = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT,
                                      start_new_session=True)
            assert worker.stdin is not None
            with worker.stdin:
                json_output.emit({**cleanup_reference(args, source, directory), "status": "running",
                                  "pid": worker.pid, "started_at": time.time(), "log": output.name},
                                 directory / "cleanup-result.json")
                worker.stdin.write(b"1")
            return worker
    except OSError as error:
        json_output.emit({**dict.fromkeys(RECORD_KEYS), "name": "close-finished", "command": command,
                          "exit_code": 127, "error": str(error)}, directory / "cleanup-result.json")
        return None


def cleanup_status(path: Path, wait: float, *, show_result: bool) -> int | None:
    deadline = time.monotonic() + wait
    while True:
        try:
            result = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            results = scan_sessions.read_json_file(path.with_name("results.json"))
            if isinstance(results, list):
                for task in results:
                    if isinstance(task, dict) and task.get("name") == "close-finished" and not task.get("result"):
                        print(f"片付けは起動していません | {task.get('error')}", file=sys.stderr)
                        return 1
            result = None
        except (OSError, ValueError) as error:
            print(f"片付けの結果を確認できません | {error}", file=sys.stderr)
            return 1
        if isinstance(result, dict) and result.get("status") == "running":
            pid = result.get("pid")
            try:
                if not isinstance(pid, int) or pid <= 0:
                    raise ProcessLookupError
                os.kill(pid, 0)
            except ProcessLookupError:
                if scan_sessions.read_json_file(path) != result:
                    continue
                print(f"片付けに失敗しました。プロセスが終了しています | {result.get('log')}", file=sys.stderr)
                return 1
            except PermissionError:
                pass
        elif isinstance(result, dict) and isinstance(result.get("exit_code"), int):
            if not show_result:
                return None
            json_output.emit(result)
            return int(result["exit_code"] != 0)
        elif result is not None:
            print(f"片付けの結果を確認できません | {path}", file=sys.stderr)
            return 1
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if show_result and result:
                json_output.emit(result)
            print(f"片付けの結果待ち | {path}", file=sys.stderr)
            return 3
        time.sleep(min(0.25, remaining))


def print_scan_recovery(args: argparse.Namespace, root: Path, scan: dict, emit: Callable[[str], None]) -> None:
    retry = scan["retry"] or {}
    captured = [Path(path) for path in (scan["stdout"], retry.get("first_stdout")) if path]
    earlier = sorted((path for path in root.glob("*/scan.json") if not path.parent.is_symlink()), reverse=True)
    for path in [*captured, *earlier]:
        try:
            scan_sessions.saved_rows(str(path))
        except (OSError, ValueError):
            continue
        break
    else:
        path = Path(scan["stdout"]).with_name("scan.json")
        emit(f"scan: 使用できる保存済み JSON がありません。完全な scan JSON を {path} に保存してください。")
    command = [str(Path(__file__).resolve()), "--resume-scan", str(path), "--orca", args.orca,
               "--state-file", str(args.state_file.expanduser()), "--output-root", str(root),
               "--timeout", str(args.timeout)]
    emit("scan: 保存済み scan から後続の読み取りと片付けを実行: " + shlex.join(command))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    show = parser.add_subparsers(dest="action").add_parser("show", help="display a saved hourly read without running commands")
    show.add_argument("name", help="saved command name or " + ", ".join(SAVED_RESULTS))
    show.add_argument("--dir", type=Path, help="saved run directory (default: current under --output-root)")
    show.add_argument("--state", help="match the state or section name")
    show.add_argument("--key", help="match a result key")
    show.add_argument("--wait", type=float, default=0, metavar="SECONDS", help="wait for cleanup-result")
    parser.add_argument("--workspace", default=hourly_runtime.workspace_path(
        os.environ.get("ORCA_WORKTREE_ID") or os.environ.get("ORCA_WORKTREE_PATH")),
        help="the hourly workspace whose old scheduled tabs cleanup may close")
    parser.add_argument("--output-root", type=Path, default=DEFAULT_READS,
                        help="parent of the unique run directory (default: %(default)s)")
    parser.add_argument("--state-file", type=Path, default=Path(hourly_state.DEFAULT_STATE))
    parser.add_argument("--orca", default=os.environ.get("ORCA_CLI_COMMAND", "orca"))
    parser.add_argument("--bin-dir", type=Path, default=Path("~/.local/share/eotel-harness/current/bin"),
                        help="installed backlog-watch, asana99_status.py, topic and project-status commands")
    parser.add_argument("--ui-owner", default=os.environ.get("TRIAGE_UI_OWNER") or "spin-dd",
                        help="GitHub owner whose screen repositories ui-server-waits reads (default: %(default)s)")
    parser.add_argument("--timeout", type=float, default=600,
                        help="seconds per read command (default: %(default)s)")
    parser.add_argument("--force", action="store_true",
                        help="run reads even when a later scheduled run already began")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--scan-prs", type=Path, metavar="SCAN_JSON",
                      help="read stale or unowned PRs referenced by assigned open issues, using these scanned worktrees")
    mode.add_argument("--resume-scan", type=Path, metavar="SCAN_JSON",
                      help="run the scan followups from a complete saved scan")
    mode.add_argument("--cleanup-from", type=Path, nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.action == "show":
        root = args.output_root.expanduser().resolve()
        if args.name == "close-finished":
            args.name = "cleanup-result"
        if not math.isfinite(args.wait) or args.wait < 0 or (args.wait and args.name != "cleanup-result"):
            parser.error("--wait requires cleanup-result and a nonnegative finite duration")
        directory = (args.dir or root / "current").expanduser().resolve()
        saved = directory / f"{args.name}.json"
        cleanup_result = directory / "cleanup-result.json"
        if args.name == "cleanup-result":
            return cleanup_status(cleanup_result, args.wait, show_result=True) or 0
        if args.name == "cleanup-ask" and cleanup_result.exists():
            if (code := cleanup_status(cleanup_result, 0, show_result=False)) is not None:
                return code
        if args.name == "cleanup-ask" and args.dir is None:
            latest = max((path for path in root.glob("*/cleanup-ask.json") if not path.parent.is_symlink()),
                         default=None)
            if latest is not None and latest.resolve() != saved.resolve():
                saved = latest
                print(f"cleanup-ask: {saved}", file=sys.stderr)
        if args.name == "cleanup-ask" and not saved.is_file():
            results = scan_sessions.read_json_file(directory / "results.json")
            if isinstance(results, list) and any(
                    isinstance(item, dict) and item.get("name") == "close-finished"
                    and item.get("result") == str(directory.resolve() / cleanup_result.name) for item in results):
                if not cleanup_result.is_file():
                    print(f"cleanup-ask: 片付けの結果待ち | {cleanup_result}", file=sys.stderr)
                    return 3
                result = scan_sessions.read_json_file(cleanup_result)
                if isinstance(result, dict) and result.get("status") == "skipped":
                    print(f"cleanup-ask: 別の片付けが実行中だったためスキップ | {cleanup_result}", file=sys.stderr)
                    return 3
                print(f"cleanup-ask: 片付けの結果を確認してください | {cleanup_result}", file=sys.stderr)
                return 1
        try:
            if args.name not in SAVED_RESULTS:
                records = json.loads((directory / "results.json").read_text(encoding="utf-8"))
                record = next((row for row in records if row.get("name") == args.name), None)
                if not record or Path(args.name).name != args.name:
                    choices = ", ".join(row["name"] for row in records if row.get("name"))
                    raise ValueError(f"保存済みの出力がありません。候補は {choices} です")
                if args.key or args.state:
                    raise ValueError("保存した標準出力には --key と --state を指定できません")
                result_path = None if args.name == "inbox" else record.get("result")
                filename = Path(result_path or record.get("stdout") or "").name
                if not filename:
                    raise ValueError(record.get("error") or "保存済みの出力がありません")
                if filename not in (args.name + ".json", args.name + ".stdout", args.name + ".retry.stdout"):
                    raise ValueError("保存した標準出力のファイル名が一致しません")
                sys.stdout.write((directory / filename).read_text(encoding="utf-8"))
                return 0
            if args.name in ("ui-server-waits", "tracker-gaps"):
                results = scan_sessions.read_json_file(directory / "results.json")
                if isinstance(results, list):
                    for result in results:
                        if result.get("name") == args.name and (changes := result.get("changes")):
                            parts = []
                            for kind in ("new", "gone"):
                                if kind in changes:
                                    keys = [key for key in changes[kind] if args.key in (None, key)]
                                    parts.append(f"{kind} {len(keys)}: {' | '.join(keys) or '-'}")
                            if parts:
                                print(" / ".join(parts))
            if args.name == "customer-reply-candidates" and args.key:
                queue = json.loads(saved.read_text(encoding="utf-8")).get("queue", [])
                matches = [item for item in queue if item["key"] == args.key]
                if matches:
                    for item in matches:
                        if args.state in (None, item.get("status"), item.get("kind"),
                                          candidate_base_kind(item.get("kind") or "")):
                            print(json.dumps(item, ensure_ascii=False, indent=2))
                    return 0
            summarize_settled = args.name == "unanswered" and args.state is None and args.key is None
            settled = 0
            for key, section, state, at, text in saved_lines(args.name, saved):
                if summarize_settled and section == "settled":
                    settled += 1
                    continue
                if args.state in (None, section, state) and (args.key is None or args.key == key):
                    if args.name == "open-asks":
                        print(f"{key} | {scan_sessions.jst_timestamp(at) or '-'} | {state} | {' '.join(text.split())[:160]}")
                        continue
                    print(f"{key} | {state} | {scan_sessions.jst_timestamp(at) or '-'} | {' '.join(text.split())[:160]}")
            if summarize_settled:
                print(f"settled: {settled}（回答の表示は --state settled または --key KEY）")
            return 0
        except (OSError, ValueError, TypeError, AttributeError, KeyError) as error:
            print(f"hourly read show: {args.name}: {error}", file=sys.stderr)
            return 1
    if args.timeout <= 0 or not (args.scan_prs or args.resume_scan or args.workspace or args.cleanup_from):
        parser.error("--workspace (or ORCA_WORKTREE_ID) and a positive --timeout are required")
    try:
        if args.cleanup_from:
            if sys.stdin.buffer.read(1) != b"1":
                return 1
            source, directory = args.cleanup_from
            return run_cleanup(args, source, directory)
        if args.scan_prs:
            json_output.emit(pr_followups(scan_sessions.saved_rows(str(args.scan_prs.expanduser())),
                                          datetime.now(timezone.utc)))
            return 0
        if not args.force:
            later = inbox_read.later_runs(args.orca, "hourly-read")
            if any(run.get("status") != "skipped_precheck" for run in later):
                for run in later:
                    print(hourly_runtime.later_run_note(run))
                print("この回は古い回です。読み取り・引き継ぎ・報告は後の回が行います。1 行で終えてください")
                return 3
            for run in later:
                print(hourly_runtime.later_run_note(run), file=sys.stderr)
        root = args.output_root.expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        history = earlier_reads(root)
        now = datetime.now(timezone.utc)
        directory = Path(tempfile.mkdtemp(prefix=now.strftime("%Y%m%dT%H%M%SZ-"), dir=root))
        if not args.resume_scan:
            latest = directory / ".current"
            latest.symlink_to(directory, target_is_directory=True)
            latest.replace(root / "current")
        results_path = directory / "results.json"
        footer = f"results: {results_path}（命令ごとの記録の配列。各記録の鍵: {'・'.join(RECORD_KEYS)}）"
        cleanup_note = 'close-finished: "$hourly_read" show cleanup-result --dir "$hourly_dir" --wait 360'
        reserved = "\n".join([saved_commands(directory, available_only=False), cleanup_note, footer, ""])
        remaining = SUMMARY_BYTES - len(reserved.encode()) - 128
        omitted = 0

        def emit(message: str) -> None:
            nonlocal remaining, omitted
            for line in message.splitlines():
                size = len(line.encode()) + 1
                if size > remaining:
                    omitted += 1
                else:
                    print(line, flush=True)
                    remaining -= size

        try:
            loaded = os.getloadavg()[0] > LOAD_LIMIT
        except OSError:
            loaded = False
        timeout = args.timeout * LOAD_TIMEOUT_FACTOR if loaded else args.timeout
        gh_user, gh_warning = github_user(directory, timeout, emit)
        emit(f"run: {directory}")
        if args.resume_scan:
            source = args.resume_scan.expanduser().resolve()
            scan_sessions.saved_rows(str(source))
            results = [gh_user, *after_scan(args, directory, source, timeout, loaded, {}, emit, gh_warning)]
            compare_reads(results, history)
            json_output.emit([*results, cleanup_reference(args, source, directory)], results_path)
            for result in results:
                print_read(result, now, emit)
            print(saved_commands(directory))
            print(cleanup_note)
            print(footer, flush=True)
            start_cleanup(args, source, directory)
            return int(any(read_failed(result) for result in results))
        inbox = read_inbox(directory, timeout, emit)
        tasks = tasks_for(args, directory)
        backlog_before = backlog_cursor()
        reachable: dict[str, bool] = {}
        reads_answers = {"lead-state", "unanswered", "pending", "scan"}
        finished: dict[str, dict] = {}
        completed: SimpleQueue[Future[dict]] = SimpleQueue()
        with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            def submit(task: ReadTask) -> None:
                pool.submit(read_with_retry, task, directory, timeout, loaded).add_done_callback(completed.put)

            for task in tasks:
                if task.name not in reads_answers:
                    submit(task)
            for _ in tasks:
                result = completed.get().result()
                finished[result["name"]] = result
                print_completion(result, emit, gh_warning, directory=directory)
                if result["name"] == "open-asks":
                    for task in tasks:
                        if task.name in reads_answers:
                            submit(task)
        retry_network(tasks, finished, directory, timeout, backlog_before, reachable, emit, gh_warning)
        results = [gh_user, inbox, *(finished[task.name] for task in tasks)]
        scan = finished["scan"]
        dependent = ("stale-asks", "requests-needing-owner", "pr-followups", "close-finished")
        cleanup_source = None
        if scan["exit_code"] == 0:
            cleanup_source = Path(scan["result"])
            results.extend(after_scan(args, directory, cleanup_source, timeout, loaded, reachable, emit, gh_warning))
        else:
            for name in dependent:
                skipped = {**dict.fromkeys(RECORD_KEYS), "name": name, "error": "skipped: scan failed"}
                print_completion(skipped, emit, gh_warning)
                results.append(skipped)
            if scan["exit_code"] == 124 or (scan["retry"] or {}).get("first_exit_code") == 124:
                print_scan_recovery(args, root, scan, emit)
        compare_reads(results, history)
        cleanup = [cleanup_reference(args, cleanup_source, directory)] if cleanup_source is not None else []
        json_output.emit([*results, *cleanup], results_path)
        previous_queue = customer_reply_queue.latest_previous_document(root, exclude=directory)
        run_started: datetime | None = None
        try:
            own = hourly_runtime.own_run(args.orca) or {}
            started_ms = own.get("startedAt") or own.get("scheduledFor")
            if isinstance(started_ms, (int, float)):
                run_started = datetime.fromtimestamp(started_ms / 1000, tz=timezone.utc)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            run_started = None
        print_read(finished["project-exceptions"], now, emit)
        report_customer_replies(
            finished, directory, now, emit, previous_queue=previous_queue, run_started=run_started,
            prepare_replies=run_started is not None,
        )
        if run_started is not None:
            try:
                previous_delivery = max((path.parent for path in root.glob(f"*/{hourly_delivery.FILENAME}")
                                         if path.parent != directory and not path.parent.is_symlink()), default=None)
                delivery = hourly_delivery.prepare(directory, previous=previous_delivery, sender=Path(args.workspace).name)
                for line in hourly_delivery.summary_lines(delivery):
                    emit(line)
                emit(f"定時の送達記録 | {Path(hourly_delivery.__file__)} --dir {directory}")
            except (OSError, ValueError, KeyError, TypeError) as error:
                emit(f"定時の送達記録を確認できません（{error}）")
        preview_tasks = {"stale-asks", "pr-followups", "backlog-watch"}
        for result in sorted(results, key=lambda item: item["name"] not in preview_tasks):
            if result["name"] != "project-exceptions":
                print_read(result, now, emit)
        if scan["exit_code"] == 0:
            queue_path = directory / "review-queue.json"
            queue = json.loads(queue_path.read_text(encoding="utf-8"))
            emit(f"review queue: {queue_path}（{len(queue['rows'])} 行）／分類: orca-row-classify {directory}")
        customer_queue_path = directory / "customer-reply-candidates.json"
        if customer_queue_path.is_file():
            queue_script = Path(__file__).with_name("customer_reply_queue.py").resolve()
            emit("customer reply queue: " + shlex.join([str(queue_script), "check", "--file", str(customer_queue_path)]))
        if omitted:
            print(f"標準出力の上限により {omitted} 行省略。詳細は results の JSON を参照してください。")
        print(saved_commands(directory))
        if cleanup_source is not None:
            print(cleanup_note)
        print(footer, flush=True)
        if cleanup_source is not None:
            start_cleanup(args, cleanup_source, directory)
        return int(any(read_failed(result) for result in results))
    except (OSError, ValueError) as error:
        print(f"hourly read: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    use_harness_account()
    sys.exit(main())
