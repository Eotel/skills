#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Stop hook for orca-session-triage: keep the turn open while the review queue is not classed.

`scan_sessions.py --review-out` writes the rows a reader must class (every
unsure row, and a stalled row whose own PR merged) to
`<state dir>/<session id>/review-queue.json`; `orca-row-classify` writes its
verdicts to `review-result.json` beside it. While a queued row has no verdict
for that same queue, the hook blocks the stop once and names the rows. It also
blocks once while an artifact this session published is still watched live:
Orca counts the tab as working while the watch runs. A missing external inbox service
is named when the triage automation is installed. A repeated stop
(`stop_hook_active`) goes through for those checks, so a broken classifier cannot
trap the session. An unread ask blocks only the latest scheduled tab until its
inbox cursor is acked; an ask the tab's own workspace sent from this Mac (its
handoff) does not count.
A scheduled turn with a verified self-matching shell wait stays open until
the shell ends.
Before AskUserQuestion in the hourly workspace, the PreToolUse hook checks for
kana or kanji in the questions, options and descriptions, and a handoff sent during this run.
After AskUserQuestion, the PostToolUse hook tells Claude to check, in one question, how to read
each answer whose chosen option sends something out (a post, merge, send, push, or production
change) while the same question carries a note. It does not judge whether they disagree. It also
names each answered question whose inbox ask a later ask of the same lane withdrew or asks
again by name (inbox_read.reissues): the lane may have asked it again with other choices.
"""

from __future__ import annotations

from contextlib import suppress
from datetime import datetime, timezone
from difflib import SequenceMatcher
import fcntl
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import socket
import subprocess
import sys
from typing import Any
import unicodedata

import answer_evidence
from commitment_store import read_document
import ask_state
import customer_reply_queue
import hourly_delivery
import handoff
import hourly_state
import inbox_read
import hourly_runtime
import hourly_shells
import lane_input
import lead_decisions
import retro
import scan_sessions

STATE_DIR = os.environ.get("TRIAGE_STATE_DIR", "~/.cache/orca-session-triage")
HOURLY_STATE = hourly_state.DEFAULT_STATE
TRIAGE_PROMPT = "/orca-session-triage"
# Kept in the session's state directory: how far the transcript was read and which artifacts are still watched.
WATCH_STATE = "artifact-watches.json"
CUSTOMER_REPLY_PASSED = "customer-reply-passed"
# `liveSubscription` of an Artifact publish result that leaves a live watch running.
LIVE_SUBSCRIPTIONS = ("arming", "connected")
# Claude Code's notice that a watch ended on its own (connection lost, artifact not found).
WATCH_LIFECYCLE = "<task-type>artifact-watch-lifecycle</task-type>"


def read_json(path: Path) -> object:
    try:
        document = read_document(path)
        return json.loads(document) if document is not None else None
    except (OSError, ValueError):
        return None


VERDICT_CLASSES = ("waiting", "blocked", "in_progress", "done_unmerged", "finished")
KEY_SUFFIX = re.compile(
    r"([・、〜～~]|[ \t　]+/[ \t　]+|[ \t　]*／[ \t　]*)([0-9]{1,10})(?:[〜～~]([0-9]{1,10}))?"
    r"(?=[ \t　]*(?:$|[\r\nをはがとのにもでへ→⇒※_・、。！？!?\x60*|()（）「」【】\[\]<>]|[:：/／.,](?![0-9])|／[ \t　]*[0-9]))")
BACKLOG_KEY = re.compile(r"(?<![\w-])[A-Z][A-Z0-9_]*-\d+(?![\w-])", re.ASCII)


JAPANESE = ("HIRAGANA LETTER", "KATAKANA LETTER", "HALFWIDTH KATAKANA LETTER",
            "CJK UNIFIED IDEOGRAPH", "CJK COMPATIBILITY IDEOGRAPH")
QUESTION_URL = re.compile(r"https?://[^\s<>()（）「」、。]+")
KANJI = re.compile(r"[\u3400-\u9fff]")
ALPHANUMERIC = re.compile(r"[a-z0-9]+")


def in_japanese(question: dict[str, Any]) -> bool:
    """Whether the question, its option labels, or their descriptions hold kana or kanji."""
    texts = [question.get("question", ""), *(value for option in question.get("options") or []
                                             for value in (option.get("label", ""), option.get("description", "")))]
    return any(unicodedata.name(char, "").startswith(JAPANESE) for text in texts for char in text)


def question_decision(hook_input: dict[str, Any], orca: str, state_dir: Path,
                      handoffs_dir: Path | None = None) -> dict[str, Any] | None:
    """Deny an hourly workspace's question until each one is in Japanese and, while another tab is appointed
    lead (hourly_state.py appoint-lead), until this run sent its handoff; with no lead the run asks itself."""
    if hook_input.get("tool_name") != "AskUserQuestion" or not hook_input.get("cwd"):
        return None
    workspace = hook_input["cwd"]
    document = read_json(Path(os.environ.get("TRIAGE_HOURLY_STATE") or HOURLY_STATE).expanduser())
    state = document if isinstance(document, dict) else {}
    lead = hourly_state.appointed_lead(state)
    root = (os.environ.get("ORCA_WORKTREE_ID", "").partition("::")[2]
            or os.environ.get("ORCA_WORKTREE_PATH") or workspace)
    target = (lead or Path.home() / "orca/workspaces/orca/triage-lead").resolve()
    if Path(root).resolve().is_relative_to(target):
        return deny(["指揮の質問はボードで受け付けます。担当の通常の ask はそのまま回答を待ちます。複数選択は単一選択の質問に分けてください。Backlog の正式な投稿承認は定時タブで承認と補足を同時に確認してください。"
                     "新しい質問は例の内容を差し替え、推奨案を先頭にして登録してください。\n"
                     """triage-notify --kind ask --waits-on 三浦さん --questions '[{"context":"機能と影響を説明します。","header":"確認","question":"どちらにしますか？","options":[{"label":"案A","description":"案Aの効果"},{"label":"案B","description":"案Bの効果"}],"recommended":"案A","multiSelect":false}]'"""])
    bindings: dict[int, list[str]] = {}
    if lead and ask_state.same_workspace(str(lead), workspace):
        entries = hourly_state.inbox_entries()
        return duplicate_question(hook_input, state, state_dir, orca, bindings, entries=entries) or claim_call(
            hook_input, state_dir, bindings, entries, orca)
    try:
        if not any(hourly_runtime.is_hourly_prompt(automation.get("prompt") or "")
                   for automation in triage_automations(orca, workspace)):
            return None
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None
    try:
        runs = hourly_runtime.scheduled_runs(orca, workspace)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        runs = []
    questions = (hook_input.get("tool_input") or {}).get("questions") or []
    reasons = []
    entries = hourly_state.inbox_entries()
    if duplicated := duplicate_question(hook_input, state, state_dir, orca, bindings, entries=entries):
        reasons.append(duplicated["hookSpecificOutput"]["permissionDecisionReason"])
    if not all(in_japanese(question) for question in questions):
        reasons.append("問いごとに、問い・選択肢・説明は、仮名か漢字を含む日本語で書いてください。")
    if lead is None:
        return deny(reasons) or claim_call(hook_input, state_dir, bindings, entries, orca)
    pane = os.environ.get("ORCA_PANE_KEY")
    started = next((run.get("startedAt") for run in runs
                    if pane and run.get("terminalPaneKey") == pane), None)
    if not isinstance(started, (int, float)):
        config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()
        session = read_json(config / "sessions" / f"{os.environ.get('CLAUDE_PID', '')}.json")
        started = session.get("startedAt") if (isinstance(session, dict) and
                  session.get("sessionId") == hook_input.get("session_id")) else None
    try:
        if not isinstance(started, (int, float)):
            raise ValueError("この回の開始時刻を確認できません")
        _, sent = handoff.SavedHandoff.newest((handoffs_dir or handoff.HANDOFFS).expanduser())
        sent_at = datetime.fromisoformat(sent.sent_at.replace("Z", "+00:00"))
        if sent_at < datetime.fromtimestamp(started / 1000, tz=timezone.utc):
            reasons.append("最後の引き継ぎはこの回の開始前です。質問の前に handoff.py send で引き継ぎを送ってください。")
    except (OSError, ValueError, LookupError, TypeError, OverflowError) as error:
        reasons.append(f"この回の引き継ぎを確認できません（{error}）。質問の前に handoff.py send で送ってください。")
    return deny(reasons) or claim_call(hook_input, state_dir, bindings, entries, orca)


def direct_input_reasons(asks: dict[str, dict], labels: dict[str, list[str]], numbers: dict[str, set[int]],
                         unmatched: set[str], state_dir: Path, orca: str) -> list[str]:
    prompts = lane_input.direct_prompts({key: ask for key, ask in asks.items()
                                         if not inbox_read.backlog_confirmation_pair(ask)}, orca)
    if not prompts:
        return []
    path = state_dir / "ask-lane-input-shown.json"
    reasons = []
    try:
        with retro.locked(path.with_suffix(".lock")):
            try:
                shown = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                shown = {}
            for ask_id, inputs in prompts.items():
                has_parts = bool(inbox_read.questions_of(asks[ask_id]))
                refs = [f"{ask_id}:{number}" for number in sorted(numbers[ask_id])]
                keys = refs + ([f"{ask_id}:?"] if ask_id in unmatched else []) or [ask_id]
                seen = [shown.setdefault(key, []) for key in keys]
                new_inputs = [(prompt, at) for prompt, at in inputs if any(at.isoformat() not in times for times in seen)]
                if not new_inputs:
                    continue
                for times in seen:
                    times.extend(at.isoformat() for _, at in new_inputs if at.isoformat() not in times)
                questions = "・".join(f"「{label}」" for label in dict.fromkeys(labels[ask_id]))
                lane = asks[ask_id].get("worktree") or asks[ask_id]["handle"]
                ref = f"{ask_id}:<質問番号>" if has_parts else ask_id
                excerpts = "、".join(f"{at.astimezone():%m/%d %H:%M}「{prompt[:80]}」" for prompt, at in new_inputs)
                reasons.append(f"{questions}（ask {ask_id}）の後、{lane} のタブに入力がありました（{excerpts}）。"
                               "三浦さんの回答なら、伺わずに担当へ "
                               f"`triage-notify --answered {ref} <答えの要約>` での記録を頼んでください。"
                               "元の ask で入力が答えている問いを確認し、対応する番号だけを指定してください。"
                               "回答でなければ、同じ AskUserQuestion をもう一度呼ぶと通ります。")
            if reasons:
                retro.atomic_text(path, json.dumps(shown, separators=(",", ":")))
    except (OSError, ValueError, AttributeError, TypeError):
        return []
    return reasons


QUESTION_CONDITIONS = re.compile(r"今週|来週|先週|今月|来月|先月|今日|本日|明日|昨日|[月火水木金土日]曜"
                                 r"|午前|午後|承認前|承認後|\d+(?:年|月|日|時|分|週)"
                                 r"|\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}:\d{2}|\d{1,2}/\d{1,2}"
                                 r"|承認を得(?:てから|た後|る前|た場合|なかった場合)|承認取得[前後]"
                                 r"|以降|以前|(?<=[0-9日時分曜])\s*まで(?:に)?|jst|utc|再起動|リスタート|稼働を続け"
                                 r"|本番|検証環境|ステージング|(?<![a-z])(?:production|prod|staging|stg)(?![a-z])"
                                 r"|(?:ある|ない|する|しない|できる|できない)(?=場合|とき)")
ASK_REFERENCE = r"[0-9a-f-]{8,36}(?::[1-9]\d*)?"
ASK_CITATION = re.compile(rf"\bask(?:\s+id)?[\s:=]+({ASK_REFERENCE})(?![a-z0-9_-])", re.I)
BARE_ASK_CITATION = re.compile(r"(?<![a-z0-9_-])[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"
                               r"(?::[1-9]\d*)?(?![a-z0-9_-])", re.I)
SAME_CONDITION = {"本日": "今日", "リスタート": "再起動", "production": "本番", "prod": "本番",
                  "staging": "ステージング", "stg": "ステージング"}
DEPLOYMENT_TARGETS = frozenset(("本番", "検証環境", "ステージング"))
ISSUE_NUMBER = re.compile(r"(?:#|＃)\s*(\d+)")
PULL_LINK = re.compile(r"^https?://[^/]+/(?:[^/?#]+/)*(?:pull|pulls|pr)/\d+(?=[/?#]|$)", re.I)
ISSUE_LINK = re.compile(r"^https?://(?:github\.com/[^/]+/[^/]+/issues/\d+"
                        r"|[^/]+\.backlog\.com/view/[A-Z0-9_]+-\d+)(?=[/?#]|$)", re.I)


def question_conditions(value: str) -> list[str]:
    return [SAME_CONDITION.get(term, term)
            for raw in QUESTION_CONDITIONS.findall(lane_input.normalized(QUESTION_URL.sub("", value)))
            if (term := raw.strip())]


def question_scope_agrees(original: dict, current: dict, *, explicit: bool = False) -> bool:
    text = current.get("question") or ""
    original_text = original.get("question") or ""
    known_links = set(QUESTION_URL.findall(answer_evidence.shown_question(original)))
    shown_links = set(QUESTION_URL.findall(answer_evidence.shown_question(current)))
    known_numbers = set(ISSUE_NUMBER.findall(lane_input.normalized(original_text)))
    shown_numbers = set(ISSUE_NUMBER.findall(lane_input.normalized(text)))
    for kind in (PULL_LINK, ISSUE_LINK):
        known_targets = {match[0].lower() for link in known_links if (match := kind.match(link))}
        shown_targets = {match[0].lower() for link in shown_links if (match := kind.match(link))}
        if known_targets and shown_targets:
            if known_targets.isdisjoint(shown_targets):
                return False
            break
    else:
        if not explicit and known_links and shown_links and known_links.isdisjoint(shown_links):
            return False
    if known_numbers and shown_numbers and known_numbers != shown_numbers:
        return False
    annotations = "".join(f"{original[key]} " for key in ("context", "impact") if original.get(key))
    if annotations:
        text = text.removeprefix(annotations)
    text = BARE_ASK_CITATION.sub("", ASK_CITATION.sub("", text))
    old_conditions, new_conditions = question_conditions(original_text), question_conditions(text)
    described_targets = {term for option in current.get("options") or [] for term in question_conditions(
        f"{option.get('label', '')} {option.get('description', '')}") if term in DEPLOYMENT_TARGETS}
    old_targets = DEPLOYMENT_TARGETS.intersection(old_conditions)
    if "この環境" in text and len(old_targets) == 1 and described_targets == old_targets:
        old_conditions = [term for term in old_conditions if term not in old_targets]
    return old_conditions == new_conditions and all(
        not current.get(key) or question_conditions(original.get(key) or "") == question_conditions(current[key])
        for key in ("context", "impact"))


def question_options_agree(left: dict, right: dict) -> bool:
    def choices(question: dict) -> dict[str, tuple[str, str]]:
        return {lane_input.option_key(option["label"]): (
                    lane_input.normalized(option["label"]).removesuffix("(推奨)").removesuffix("(recommended)").strip(),
                    lane_input.normalized(str(option.get("description") or "")))
                for option in question.get("options") or [] if isinstance(option, dict) and option.get("label")}

    first, second = choices(left), choices(right)
    if not first or not second:
        return True
    if first.keys() != second.keys() or bool(left.get("multiSelect")) != bool(right.get("multiSelect")):
        return False
    for key, (label, description) in first.items():
        other_label, other_description = second[key]
        if label == other_label:
            if not description or not other_description or description == other_description:
                continue
        elif key not in (label, other_label) or not description or not other_description:
            return False
        elif description == other_description:
            continue
        if question_conditions(description) != question_conditions(other_description):
            return False
        wording = SequenceMatcher(None, description, other_description, autojunk=False)
        if ALPHANUMERIC.findall(description) != ALPHANUMERIC.findall(other_description):
            return False
        if (wording.ratio() < 0.6 if label == other_label else wording.find_longest_match().size < 24):
            return False
        if any(
                action == "replace" and end - start <= 8 and other_end - other_start <= 8
                and KANJI.search(description[start:end]) and KANJI.search(other_description[other_start:other_end])
                for action, start, end, other_start, other_end in wording.get_opcodes()):
            return False
    return True


@cache
def workspace_repo_matches(location: Path, environment: str, repo: str, orca: str) -> bool:
    if location.parent.name == repo:
        return True
    try:
        if not environment:
            origin = subprocess.check_output(["git", "-C", str(location), "remote", "get-url", "origin"],
                                             text=True, stderr=subprocess.DEVNULL, timeout=2).strip()
            return origin.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1].removesuffix(".git") == repo
        page = orca_result(orca, "worktree", "list", "--environment", environment, "--repo", f"name:{repo}",
                           "--limit", str(hourly_runtime.WORKTREE_LIMIT))
        worktrees = page["worktrees"]
        if page.get("truncated") or page.get("totalCount", len(worktrees)) != len(worktrees):
            return False
        return any(item.get("path") == str(location) for item in worktrees)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return False


def worker_scope(entry: dict, rows: set[str], remote_hosts: dict, orca: str) -> bool:
    if not rows:
        return True
    local = os.environ.get("TRIAGE_HOST") or socket.gethostname()
    for row in rows:
        environment, _, workspace = row.rpartition("::")
        location = Path(workspace)
        if location.name != entry.get("worktree"):
            continue
        host = (remote_hosts.get(environment) or {}).get("report_host") if environment else local
        repo = entry.get("repo")
        if host and entry.get("host") in (None, host) and (not repo or workspace_repo_matches(location, environment, repo, orca)):
            return True
    return False


def registered_scope(question: dict, entries: list[dict],
                     handoff_ids: dict[str, ask_state.HandoffBinding]) -> list[tuple[str, frozenset[int]]]:
    scoped = []
    for ask_id, numbers in ask_state.references(question, entries, bindings=handoff_ids):
        if not numbers:
            original = next(entry for entry in entries if entry.get("id") == ask_id)
            matched = [number for number, part in enumerate(inbox_read.questions_of(original), 1)
                       if isinstance(part, dict) and question.get("question")
                       in (part.get("question"), answer_evidence.shown_question(part))]
            if len(matched) == 1:
                numbers = frozenset(matched)
        scoped.append((ask_id, numbers))
    return scoped


ISSUE_KEY = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9_]*-\d+(?!\d)")
ASK_ID_TOKEN = re.compile(r"(?<![0-9a-z_-])[0-9a-f]{8}[0-9a-f-]{0,28}(?::[1-9]\d*)?(?![0-9a-z_-])", re.I)
FOLLOWUP_ACKNOWLEDGMENT = re.compile(r"後続(?:の\s*ask)?[\s:：]*$", re.I)
LANE_NAME_MIN = 6
FOLLOWUPS_SHOWN = "ask-followups-shown.json"


def acknowledged_follow_ups(text: str) -> set[str]:
    """The ask ids the text cites right after 後続: follow-ups it has read, not the asks it is about."""
    return {match.group().lower().partition(":")[0] for match in ASK_ID_TOKEN.finditer(text)
            if FOLLOWUP_ACKNOWLEDGMENT.search(text[:match.start()])}


def asking_elsewhere(label: str, item: dict, handoff_ids: dict[str, ask_state.HandoffBinding]) -> str:
    return (f"「{label}」は {item['by']} が伺い中です（{item['at']}、行 {item['row']}、"
            f"鍵 {', '.join(ask_state.active_keys(item, handoff_ids))}、問い {item['id']}）。重ねて伺わないでください。")


def question_text(question: dict) -> str:
    """The header, the question as shown, and its options' labels and descriptions."""
    options = [f"{option.get('label', '')} {option.get('description', '')}"
               for option in question.get("options") or [] if isinstance(option, dict)]
    return " ".join([str(question.get("header") or ""), answer_evidence.shown_question(question), *options])


def keyed_asks(question: dict, asks: list[inbox_read.OpenAsk],
               entries: list[dict]) -> tuple[list[tuple[inbox_read.OpenAsk, frozenset[int]]], str]:
    """The open asks the question names by an id of 8 or more characters, none when every named ask is closed;
    with no id named, those that share one of its issue keys or whose worktree name it holds. The second value
    says which of the two found them."""
    text = question_text(question)
    by_id = {str(ask.report["id"]): ask for ask in asks}
    acknowledged = acknowledged_follow_ups(text)
    named = list(dict.fromkeys(ref for token in ASK_ID_TOKEN.findall(text)
                               if token.lower().partition(":")[0] not in acknowledged
                               and (ref := ask_state.reference(token.lower(), entries))))
    if named:
        return [(by_id[ask_id], numbers) for ask_id, numbers in named if ask_id in by_id], "ask の ID"
    keys = set(ISSUE_KEY.findall(text))
    shared = [(ask, frozenset()) for ask in asks
              if keys & set(ISSUE_KEY.findall(json.dumps([ask.report.get("text"), ask.report.get("questions")],
                                                         ensure_ascii=False)))
              or len(name := str(ask.report.get("worktree") or "")) >= LANE_NAME_MIN and name in text]
    return shared, "課題キーか作業場名"


def unbound_question_reasons(index: int, question: dict, asks: list[inbox_read.OpenAsk], entries: list[dict],
                             claims: dict, cwd: str, bindings: dict[int, list[str]]) -> list[str]:
    """Bind a question no recorded question or matching option tied to an ask to the one open ask it names by
    id, issue key, or worktree name; when several share them, the reason to cite one."""
    found, how = keyed_asks(question, asks, entries)
    label = question.get("header") or question.get("question") or ""
    if len({ask.report["id"] for ask, _ in found}) > 1:
        mine = [(ask, numbers) for ask, numbers in found
                if (claim := claims.get(ask.report["id"])) and ask_state.same_workspace(claim.by, cwd)]
        if len(mine) != 1:
            listing = "、".join(dict.fromkeys(f"{str(ask.report['id'])[:8]}（{inbox_read.source_of(ask.report)}）"
                                             for ask, _ in found))
            return [f"「{label}」は{how}が未回答の ask {listing} と重なり、どの ask の問いか決まりません。"
                    "伺う ask の ID を「ask <ID>」（問いが複数ある ask は「ask <ID>:<番号>」）の形で問いに引用するか、"
                    "inbox claim <ID> --by <この作業場> で claim してから伺ってください。"]
        found = mine
    if not found:
        return []
    ask, numbers = found[0]
    ask_id = str(ask.report["id"])
    if not inbox_read.questions_of(ask.report):
        bindings.setdefault(index, []).append(ask_id)
        return []
    left = [number for number in (sorted(numbers) or ask.open_questions) if number in ask.open_questions]
    if not numbers and len(left) > 1:
        return [f"「{label}」は ask {ask_id[:8]}（{inbox_read.source_of(ask.report)}）の問いですが、未回答の問いが "
                f"{len(left)} 件あります。「ask {ask_id[:8]}:<番号>」の形で問いに引用してください。"]
    bindings.setdefault(index, []).extend(f"{ask_id}:{number}" for number in left)
    return []


def followup_reasons(questions: list[dict], bindings: dict[int, list[str]], entries: list[dict],
                     state_dir: Path) -> list[str]:
    """Once per pair, the asks the same lane sent after a bound ask, unless the question cites them."""
    path = state_dir / FOLLOWUPS_SHOWN
    document = read_json(path)
    shown = document if isinstance(document, dict) else {}
    displayed = {key.partition(":")[0] for keys in bindings.values() for key in keys}
    reasons = []
    for index, keys in bindings.items():
        question = questions[index]
        text = question_text(question).lower()
        for ask_id in dict.fromkeys(key.partition(":")[0] for key in keys):
            ask = next((item for item in entries if item.get("kind") == "ask" and item.get("id") == ask_id), None)
            if not ask or inbox_read.backlog_confirmation(ask):
                continue
            fresh = [item for item in inbox_read.followups(ask, entries)
                     if item.get("kind") == "ask" and item.get("id") not in displayed
                     and str(item.get("id"))[:8].lower() not in text
                     and f"{ask_id}>{item.get('id')}" not in shown]
            if not fresh:
                continue
            for item in fresh:
                shown[f"{ask_id}>{item.get('id')}"] = datetime.now(timezone.utc).isoformat()
            advice = ("前提が変わっていないかを読み、後続の ask の ID を「後続 <ID>」の形で問いに引用して伺い直してください。"
                      "変わっていなければ、同じ問いをもう一度呼ぶと通ります。")
            reasons.append(f"「{question.get('header') or question.get('question')}」の ask {ask_id[:8]}"
                           f"（{inbox_read.source_of(ask)}）の後に、同じ作業場から ask が届いています（"
                           + " / ".join(inbox_read.followup_line(item) for item in fresh) + "）。" + advice)
    if reasons:
        scan_sessions.write_json_atomically(path, shown)
    return reasons


def duplicate_question(hook_input: dict, state: dict, state_dir: Path, orca: str,
                       bindings: dict[int, list[str]] | None = None, *, entries: list[dict] | None = None) -> dict | None:
    if entries is None:
        entries = hourly_state.inbox_entries()
    path = inbox_read.answers_path()
    answers = inbox_read.answer_records(path)
    answers.update(lane_input.inferred_answers(inbox_read.paths()[0], path, orca))
    claims = inbox_read.read_claims(inbox_read.claims_path())
    withdrawn = inbox_read.withdrawal_times(entries)
    handoff_ids = ask_state.handoff_bindings((item.decision, item.ask_id) for item in
                                             lead_decisions.handed_off(lead_decisions.HANDED_OFF_LOG.expanduser()) if item.ask_id)
    remote_config = Path(os.environ.get("TRIAGE_PULL_CONFIG") or "~/.cache/orca-briefs/remote-inboxes.json").expanduser()
    remote_data = read_json(remote_config)
    remote_hosts = remote_data.get("hosts", {}) if isinstance(remote_data, dict) else {}
    questions = (hook_input.get("tool_input") or {}).get("questions") or []
    cwd, session = hook_input["cwd"], hook_input.get("session_id")
    reasons = []
    uncovered: dict[str, dict] = {}
    labels: dict[str, list[str]] = {}
    asked_numbers: dict[str, set[int]] = {}
    unmatched: set[str] = set()
    referenced: set[int] = set()
    for index, question in enumerate(questions):
        text, header = question.get("question") or "", question.get("header") or ""
        recorded = list(state.get("questions", {}).values())
        mine = [item for item in recorded if item.get("session") == session
                and ask_state.same_workspace(item.get("asked_in") or "", cwd)
               and item.get("answer") is None and not item.get("withdrawn_at")]
        own = [item for item in mine if item.get("question") == text]
        if not own and header:
            own = [item for item in mine if item.get("header") == header
                   and question_scope_agrees(item, question)]
        if own:
            matched = [max(own, key=lambda item: item.get("asked_at") or "")]
        else:
            matched = [item for item in recorded if item.get("question") == text]
            placements = {(item.get("row"), item.get("decision"), tuple(item.get("covers") or [])) for item in matched}
            if len(placements) > 1:
                matched = []
        refs = [ref for item in matched for ref in ask_state.references(item, entries, bindings=handoff_ids)]
        for ask_id, numbers in list(refs):
            original = inbox_read.questions_of(next(item for item in entries if item.get("id") == ask_id))
            parts = [original[n - 1] for n in numbers if 0 < n <= len(original)] if numbers else original
            if parts and all(isinstance(part, dict) and (not question_options_agree(part, question)
                                                         or not question_scope_agrees(part, question)) for part in parts):
                refs.remove((ask_id, numbers))
                matched = [item for item in matched
                           if (ask_id, numbers) not in ask_state.references(item, entries, bindings=handoff_ids)]
        presented = answer_evidence.shown_question(question)
        without_links = QUESTION_URL.sub("", presented)
        acknowledged = acknowledged_follow_ups(presented)
        cited = [token.lower() for token in dict.fromkeys([
            *ASK_CITATION.findall(without_links), *BARE_ASK_CITATION.findall(without_links)])
            if token.lower().partition(":")[0] not in acknowledged]
        tokens = cited or [token for token in re.findall(rf"(?<![\w-]){ASK_REFERENCE}(?![\w-])", presented)
                           if token.lower().partition(":")[0] not in acknowledged]
        exact = [(entry["id"], frozenset((number,))) for entry in entries if inbox_read.backlog_confirmation_pair(entry)
                 for number, part in enumerate(entry["questions"], start=1)
                 if text == inbox_read.ask_user_question(part)["question"]]
        named = exact or [ref for token in tokens if (ref := ask_state.reference(token, entries))]
        if not exact and cited and len(cited) != len(named):
            continue
        numbered = [ref for ref in named if ref[1] and (entry := next(e for e in entries if e.get("id") == ref[0]))
                    and max(ref[1]) <= len(inbox_read.questions_of(entry))]
        if len(set(numbered)) == 1:
            ask_id, numbers = numbered[0]
            original_parts = inbox_read.questions_of(next(e for e in entries if e.get("id") == ask_id))
            if any(isinstance(part := original_parts[number - 1], dict)
                   and (not question_options_agree(part, question)
                        or not question_scope_agrees(part, question, explicit=True)) for number in numbers):
                continue
            refs = numbered[:1]
        elif named or not refs or any(not numbers for _, numbers in refs):
            workers = {row for item in matched if (row := item.get("row"))}
            named_ids = {ref[0] for ref in named}
            originals = [(str(entry["id"]), number, original)
                         for entry in entries if entry.get("kind") == "ask" and entry.get("id")
                         and (entry["id"] in named_ids if named_ids else worker_scope(entry, workers, remote_hosts, orca))
                         for number, original in enumerate(inbox_read.questions_of(entry), start=1)
                         if isinstance(original, dict) and (named_ids or not header or original.get("header") == header)
                         and question_options_agree(original, question)
                         and question_scope_agrees(original, question, explicit=bool(named_ids))
                         and (named_ids or entry["id"] not in withdrawn and f"{entry['id']}:{number}" not in withdrawn)]
            shown = [(ask_id, frozenset((number,))) for ask_id, number, original in originals
                     if text in (original.get("question"), answer_evidence.shown_question(original))]
            if not shown and header:
                links = set(QUESTION_URL.findall(presented))
                shown = [(ask_id, frozenset((number,))) for ask_id, number, original in originals
                         if named_ids or links.intersection(QUESTION_URL.findall(answer_evidence.shown_question(original)))]
            if named_ids and len(shown) == 1:
                refs = shown
            elif len(named_ids) == 1:
                if not originals and any(inbox_read.questions_of(entry) for entry in entries if entry.get("id") in named_ids):
                    continue
                refs = [(next(iter(named_ids)), frozenset())]
            elif refs:
                for index, (ask_id, numbers) in enumerate(refs):
                    candidates = [parts for original, parts in shown if original == ask_id]
                    if not numbers and len(candidates) == 1:
                        refs[index] = ask_id, candidates[0]
            elif len(shown) == 1:
                refs.extend(shown)
        if named:
            matched = [item for item in matched if any(ask_state.overlaps(ref, other) for ref in refs
                       for other in registered_scope(item, entries, handoff_ids))]
        if refs:
            referenced.add(index)
        for ref in dict.fromkeys(refs):
            ask_id, numbers = ref
            ask = next(entry for entry in entries if entry.get("id") == ask_id)
            if ask_state.covered(ref, list(answers), entries):
                parts = numbers or range(1, len(inbox_read.questions_of(ask)) + 1)
                covered = inbox_read.answer_parts(ask_id, parts, answers)
                facts = [f"{ask.get('worktree') or ask_id} の回答「{record['note']}」"
                         if record.get("how") in inbox_read.LANE_ANSWERS | {inbox_read.HOURLY_CORRECTION} and record.get("note")
                         else record.get("ts") or "時刻不明" for record in covered]
                facts = list(dict.fromkeys(facts))
                reasons.append(f"「{header or text}」は ask {ask_id} の回答済みの問いです（{'、'.join(facts)}）。"
                               "記録された回答を確認してください。")
            else:
                uncovered[ask_id] = ask
                labels.setdefault(ask_id, []).append(text or header)
                asked_numbers.setdefault(ask_id, set()).update(numbers)
                if not numbers and inbox_read.questions_of(ask):
                    unmatched.add(ask_id)
                elif bindings is not None:
                    ids = [f"{ask_id}:{number}" for number in sorted(numbers)] if numbers else [ask_id]
                    bindings.setdefault(index, []).extend(ids)
            parts = numbers or range(1, len(inbox_read.questions_of(ask)) + 1)
            candidates = ([inbox_read.question_claim(claims, ask_id, number) for number in parts]
                          if parts else [claims.get(ask_id)])
            for claim in dict.fromkeys(claim for claim in candidates if claim):
                if not ask_state.same_workspace(claim.by, cwd):
                    reasons.append(f"「{header or text}」の ask {ask_id} は {claim.by} が claim 中です（{claim.at}）。重ねて伺わないでください。")
        for item in matched:
            if item.get("answer") is not None:
                reasons.append(f"「{header or text}」は hourly_state の回答済みの問いです（{item.get('answered_at')}）。答えを読んでください。")
        related = {value for item in matched for value in [item.get("decision"), *(item.get("covers") or [])]
                   if value and ask_state.same_bound_ask(item, handoff_ids.get(value), value)}
        for item in ask_state.active(state):
            same = ask_state.same_workspace(item["by"], cwd)
            if same and (not item["session"] or item["session"] == session):
                continue
            held = (registered_scope(item["record"], entries, handoff_ids) if named else
                    ask_state.references(item["record"], entries, bindings=handoff_ids))
            overlap = any(ask_state.overlaps(ref, other) for ref in refs for other in held)
            keys = ask_state.active_keys(item, handoff_ids)
            if item["record"] in matched or related.intersection(keys) or overlap:
                reasons.append(asking_elsewhere(header or text, item, handoff_ids))
    if bindings is not None:
        still_open = inbox_read.open_asks(entries, frozenset(answers) | frozenset(withdrawn))
        for index, question in enumerate(questions):
            if index not in referenced:
                reasons.extend(unbound_question_reasons(index, question, still_open, entries, claims, cwd, bindings))
                label = question.get("question") or question.get("header") or ""
                bound = []
                for key in bindings.get(index, []):
                    ask_id, _, number = key.partition(":")
                    uncovered[ask_id] = next(entry for entry in entries if entry.get("id") == ask_id)
                    labels.setdefault(ask_id, []).append(label)
                    asked_numbers.setdefault(ask_id, set()).update([int(number)] if number else [])
                    bound.append((ask_id, frozenset([int(number)] if number else [])))
                for item in ask_state.active(state) if bound else []:
                    if ask_state.same_workspace(item["by"], cwd) and (not item["session"] or item["session"] == session):
                        continue
                    if any(ask_state.overlaps(ref, other) for ref in bound
                           for other in registered_scope(item["record"], entries, handoff_ids)):
                        reasons.append(asking_elsewhere(label, item, handoff_ids))
        reasons.extend(followup_reasons(questions, bindings, entries, state_dir))
    reasons.extend(direct_input_reasons(uncovered, labels, asked_numbers, unmatched, state_dir, orca))
    return deny(list(dict.fromkeys(reasons)))


def binding_file(hook_input: dict, state_dir: Path) -> Path | None:
    session, call = (hook_input.get(key) for key in ("session_id", "tool_use_id"))
    if not isinstance(session, str) or not session or not isinstance(call, str) or not call:
        return None
    key = hashlib.sha256(f"{session}\n{call}".encode()).hexdigest()
    return state_dir / "ask-tool-bindings" / f"{key}.json"


def reworded_backlog_confirmations(questions: list[dict], bindings: dict[int, list[str]],
                                   entries: list[dict]) -> list[str]:
    """backlog-post counts a permission only when the answered question and the chosen option are its
    confirmation as inbox_read.ask_user_question shows it, so a reworded one cannot permit the post."""
    asks = {item["id"]: item for item in entries if item.get("kind") == "ask" and item.get("id")}
    reasons = []
    for index, keys in bindings.items():
        question = questions[index] if index < len(questions) else {}
        labels = sorted(str(option.get("label")) for option in question.get("options") or []
                        if isinstance(option, dict))
        for key in dict.fromkeys(keys):
            ask_id, _, number = key.partition(":")
            ask = asks.get(ask_id, {})
            if not inbox_read.backlog_confirmation(ask):
                continue
            parts = ask.get("questions") or []
            for part in ([parts[int(number) - 1]] if number.isdigit() and 0 < int(number) <= len(parts) else parts):
                if not isinstance(part, dict):
                    continue
                expected = inbox_read.ask_user_question(part)
                if (question.get("question") != expected["question"]
                        or bool(question.get("multiSelect")) != expected["multiSelect"]
                        or labels != sorted(option["label"] for option in expected["options"])
                        or inbox_read.backlog_confirmation_pair(ask) and question != expected):
                    reasons.append(
                        f"「{question.get('header') or ask_id[:8]}」は backlog-post の投稿の確認 {ask_id[:8]} です。"
                        "backlog-post は、問いの文面と選択肢の名前が完全に一致する答えだけを投稿の許可として数えます。"
                        "この確認とは別の問いなら、その問いが扱う ask の ID を「ask <ID>」の形で引用してください。"
                        "この確認を伺うなら、言い換えや追記をせず、次の問いをそのまま伺ってください: "
                        + json.dumps(expected, ensure_ascii=False))
    keys = [key for values in bindings.values() for key in dict.fromkeys(values)]
    for ask_id in dict.fromkeys(key.partition(":")[0] for key in keys):
        ask = asks.get(ask_id, {})
        parts = inbox_read.questions_of(ask)
        if not inbox_read.backlog_confirmation_pair(ask):
            continue
        expected = [inbox_read.ask_user_question(part) for part in parts]
        bound = sorted(key for key in keys if key.partition(":")[0] == ask_id)
        if bound != [f"{ask_id}:1", f"{ask_id}:2"] or any(
                sum(question.get("question") == part["question"] for question in questions) != 1 for part in expected):
            reasons.append(f"確認 {ask_id[:8]} の承認と補足は同じ質問画面で伺ってください。"
                           "片方が回答済みの場合は、担当が確認全体を取り下げてから作り直してください。"
                           + json.dumps(expected, ensure_ascii=False))
    return reasons


def claim_call(hook_input: dict, state_dir: Path, bindings: dict[int, list[str]], previous: list[dict],
               orca: str) -> dict | None:
    if reworded := reworded_backlog_confirmations((hook_input.get("tool_input") or {}).get("questions") or [],
                                                  bindings, previous):
        return deny(reworded)
    if not bindings or (path := binding_file(hook_input, state_dir)) is None:
        return None
    cwd = str(Path(hook_input["cwd"]).resolve())
    entries = hourly_state.inbox_entries()
    answers = inbox_read.answer_records(inbox_read.answers_path())
    withdrawn = set(inbox_read.withdrawal_times(entries)) | {key for key, answer in answers.items()
                                                              if answer.get("how") == "triage-notify --withdraws"}
    open_asks = inbox_read.open_asks(entries, frozenset(answers) | withdrawn)
    open_keys = inbox_read.open_claim_keys(open_asks)
    superseded = inbox_read.superseded_backlog_asks(entries)
    wanted = list(dict.fromkeys(key for keys in bindings.values() for key in keys))
    originals = {item["id"]: item for item in previous if item.get("kind") == "ask" and item.get("id")}
    changes = []
    for key in wanted:
        ask_id, _, number = key.partition(":")
        original = originals.get(ask_id, {})
        lane = inbox_read.source_of(original) or "-"
        if replacement := superseded.get(ask_id):
            changes.append(f"確認 {ask_id} は更新されています。新しい確認 {replacement} を参照してください。")
            continue
        if key not in open_keys:
            state = ("取り下げ" if key in withdrawn or ask_id in withdrawn else
                     "回答済み" if key in answers or ask_id in answers or not number and any(
                         ref.startswith(f"{ask_id}:") and ref not in withdrawn for ref in answers) else "受付終了")
            changes.append(f"ask {key}（{lane}）は {state}")
        if inbox_read.backlog_confirmation(original):
            continue
        for ask in open_asks:
            report = ask.report
            if report["id"] not in originals and inbox_read.source_of(report) == lane:
                changes.append(f"ask {key}（{lane}）と同じ作業場から新しい ask {report['id']} が届きました")
    for run in inbox_read.later_runs(orca, "stop_check"):
        if run.get("status") != "skipped_precheck":
            changes.append(f"ask {', '.join(wanted)}。{hourly_runtime.later_run_note(run)}")
    if changes:
        return deny(list(dict.fromkeys(changes)))
    reviews = [key for key in wanted if inbox_read.backlog_confirmation(originals.get(key.partition(":")[0], {}))]
    questions = (hook_input.get("tool_input") or {}).get("questions") or []
    reviews_only = reviews == wanted and all(bindings.get(index) for index in range(len(questions)))
    live_inbox = inbox_read.paths()[0] if reviews else None
    paired = any(inbox_read.backlog_confirmation_pair(originals.get(key.partition(":")[0], {})) for key in wanted)
    try:
        if reviews:
            claims = inbox_read.read_claims(inbox_read.claims_path())
            for ask_id in dict.fromkeys(key.partition(":")[0] for key in reviews):
                parts = [key for key in reviews if key.partition(":")[0] == ask_id]
                starts = [at for key in parts for claim in inbox_read.overlapping_claims(claims, key, open_keys)
                          if (at := scan_sessions.parse_time(claim.at)) is not None]
                since = min(starts).isoformat() if starts else None
                permissions = inbox_read.claim_permissions(parts, entries, cwd, since, orca=orca, open_keys=open_keys,
                                                            mixed_call=not reviews_only)
                if blocked := list(dict.fromkeys(item.reason for item in permissions.values() if not item.allowed)):
                    return deny(blocked)
        taken = inbox_read.record_claims(inbox_read.claims_path(), wanted, cwd, open_keys, live_inbox=live_inbox,
                                         session=hook_input["session_id"] if paired else None,
                                         call=hook_input["tool_use_id"] if paired else None,
                                         pane=inbox_read.claimant_pane())
    except ValueError as error:
        return deny([str(error)])
    if taken:
        return deny([f"ask {claim.id} は {inbox_read.claim_label(claim)}。重ねて伺わないでください。" for claim in taken])
    scan_sessions.write_json_atomically(path, {"cwd": cwd, "parts": bindings})
    return None


def record_call_answers(hook_input: dict, state_dir: Path, entries: list[dict], blocked_questions: set[str],
                        blocked_asks: set[str]) -> None:
    response = hook_input.get("tool_response")
    if (not isinstance(response, dict) or not isinstance(response.get("answers"), dict)
            or (path := binding_file(hook_input, state_dir)) is None or not path.is_file()):
        return
    binding = read_json(path)
    cwd = str(Path(hook_input["cwd"]).resolve())
    if not isinstance(binding, dict) or cwd != binding.get("cwd"):
        return
    log = inbox_read.answers_path()
    recorded = inbox_read.answered_ids(log)
    withdrawn = inbox_read.withdrawal_times(entries)
    claim_path = inbox_read.claims_path()
    claims = inbox_read.read_claims(claim_path)
    questions = (hook_input.get("tool_input") or {}).get("questions") or response.get("questions") or []
    annotations = response.get("annotations") or {}
    replies = {}
    tagged = {key for refs in binding["parts"].values() for key in refs}
    reviews = {ask["id"]: [inbox_read.ask_user_question(part) for part in ask["questions"]]
               for ask in entries if inbox_read.backlog_confirmation_pair(ask)
               and any(f"{ask['id']}:{number}" in tagged for number in (1, 2))}
    blocked_asks = blocked_asks | {ask_id for ask_id, prompts in reviews.items()
                                  if any(prompt["question"] in blocked_questions for prompt in prompts)}
    paired = {f"{ask_id}:{number}": prompt for ask_id, prompts in reviews.items() if ask_id not in blocked_asks
              for number, prompt in enumerate(prompts, start=1)}
    for index, question in enumerate(questions):
        wording = question.get("question")
        answer = response["answers"].get(wording)
        if wording in blocked_questions or not isinstance(answer, str) or not answer.strip():
            continue
        note = (annotations.get(wording) or {}).get("notes") if isinstance(annotations, dict) else None
        text = f"{answer}\n{note}" if note else answer
        keys = [key for key in binding["parts"].get(str(index), ()) if key not in recorded
                and (whole := key.partition(":")[0]) not in recorded and key not in withdrawn
                and whole not in withdrawn and whole not in reviews and whole not in blocked_asks
                and key not in blocked_asks
                and not (key == whole and any(held.startswith(f"{key}:") for held in blocked_asks))
                and (claim := claims.get(key)) is not None
                and ask_state.same_workspace(claim.by, cwd)]
        replies.update(dict.fromkeys(keys, text))
    if paired:
        for key, question in paired.items():
            whole = key.partition(":")[0]
            if (key not in tagged or whole in withdrawn or key in withdrawn
                    or (claim := claims.get(key)) is None or not ask_state.same_workspace(claim.by, cwd)):
                raise ValueError(f"確認 {whole} の claim または受付状態が変わりました。新しい確認を参照してください。")
            wording = question["question"]
            answer = response["answers"][wording]
            note = (annotations.get(wording) or {}).get("notes") if isinstance(annotations, dict) else None
            replies[key] = f"{answer}\n{note}" if note else answer
        with inbox_read.paths()[0].open("rb") as inbox:
            fcntl.flock(inbox, fcntl.LOCK_SH)
            with retro.locked(claim_path.with_name(claim_path.name + ".lock")):
                current = hourly_state.inbox_entries()
                problems = backlog_answer_problems(hook_input, current, state_dir)
                if new_problems := [reason for ask_id, reason in problems.items() if ask_id not in blocked_asks]:
                    raise ValueError(" ".join(new_problems))
                cancelled = inbox_read.withdrawal_times(current)
                claims = inbox_read.read_claims(claim_path)
                replies = {key: text for key, text in replies.items() if key not in cancelled
                           and key.partition(":")[0] not in cancelled and (claim := claims.get(key)) is not None
                           and (claim.by, claim.session, claim.call) == (
                               cwd, hook_input["session_id"], hook_input["tool_use_id"])}
                for key in paired:
                    whole = key.partition(":")[0]
                    if (whole in cancelled or key in cancelled or (claim := claims.get(key)) is None
                            or not ask_state.same_workspace(claim.by, cwd)
                            or (claim.session, claim.call) != (hook_input["session_id"], hook_input["tool_use_id"])):
                        raise ValueError(f"確認 {whole} の claim または受付状態が変わりました。新しい確認を参照してください。")
                inbox_read.record_answers(log, list(replies), inbox_read.HOURLY_ANSWER, notes=replies,
                                          sender={"worktree": cwd, "session": hook_input["session_id"],
                                                  "call": hook_input["tool_use_id"]},
                                          require_unanswered=paired)
    elif replies:
        inbox_read.record_answers(log, list(replies), inbox_read.HOURLY_ANSWER, notes=replies,
                                  sender={"worktree": cwd, "session": hook_input["session_id"]})


# An option that sends something out of this session: a post, merge, send, push, or production change.
OUTWARD = re.compile(r"投稿|merge|マージ|送(?:る|り|っ|信)|push|本番", re.IGNORECASE)


def backlog_answer_problems(hook_input: dict, entries: list[dict], state_dir: Path) -> dict[str, str]:
    if hook_input.get("tool_name") != "AskUserQuestion":
        return {}
    response = hook_input.get("tool_response")
    if (not isinstance(response, dict) or not isinstance(answers := response.get("answers"), dict)
            or (path := binding_file(hook_input, state_dir)) is None or not path.is_file()):
        return {}
    binding = read_json(path)
    if not isinstance(binding, dict) or binding.get("cwd") != str(Path(hook_input["cwd"]).resolve()):
        return {}
    bound = {key.partition(":")[0] for refs in binding.get("parts", {}).values() for key in refs}
    returned = response.get("questions") or (hook_input.get("tool_input") or {}).get("questions") or []
    received = {question.get("question") for question in returned if isinstance(question, dict)}
    superseded = inbox_read.superseded_backlog_asks(entries)
    queued = inbox_read.queued_backlog_reviews(entries)
    withdrawn = inbox_read.withdrawal_times(entries)
    problems = {}
    for ask in entries:
        if ask.get("id") not in bound or not inbox_read.backlog_confirmation(ask):
            continue
        ask_id = ask["id"]
        if replacement := superseded.get(ask_id):
            problems[ask_id] = f"確認 {ask_id} は更新されています。新しい確認 {replacement} を参照してください。"
            continue
        if ask_id in queued or ask_id in withdrawn:
            problems[ask_id] = f"確認 {ask_id} は受付を終了しています。担当に投稿条件の再確認を依頼してください。"
            continue
        if not inbox_read.backlog_confirmation_pair(ask):
            continue
        prompts = [inbox_read.ask_user_question(part)["question"] for part in ask["questions"]]
        if not all(prompt in received and isinstance(answer := answers.get(prompt), str) and answer.strip()
                   for prompt in prompts):
            problems[ask_id] = (f"確認 {ask_id} の承認と補足の両方を照合できませんでした。"
                                "担当が --withdraws で確認全体を取り下げてから作り直してください。")
    return problems


def noted_outward_answers(hook_input: dict[str, Any], entries: list[dict]) -> dict[str, str]:
    """Each answered question, as `header: chosen labels (メモ: notes)`, whose chosen option sends
    something out while the same question carries a note."""
    if hook_input.get("tool_name") != "AskUserQuestion":
        return {}
    response = hook_input.get("tool_response")
    if not isinstance(response, dict):
        return {}
    answers, annotations = response.get("answers") or {}, response.get("annotations") or {}
    if not isinstance(annotations, dict) or not annotations:
        return {}
    backlog_holds = {}
    for ask in entries:
        if not inbox_read.backlog_confirmation(ask) or not inbox_read.questions_of(ask):
            continue
        first = ask["questions"][0]
        prompt = inbox_read.ask_user_question(first)
        if any(option["label"] == "投稿を保留" for option in first["options"]):
            label = "投稿を保留" + (inbox_read.RECOMMENDED_MARK if first.get("recommended") == "投稿を保留" else "")
            backlog_holds[prompt["question"]] = (prompt, label)
    found = {}
    for question in response.get("questions") or (hook_input.get("tool_input") or {}).get("questions") or []:
        text = question.get("question", "")
        note = (annotations.get(text) or {}).get("notes") if isinstance(annotations.get(text), dict) else None
        answer = answers.get(text)
        if not (isinstance(note, str) and note.strip() and isinstance(answer, str)):
            continue
        if backlog_holds.get(text) == (question, answer):
            continue
        picked = set(answer.split(", ")) | {answer}
        chosen = [option for option in question.get("options") or [] if option.get("label") in picked]
        if any(OUTWARD.search(f"{option.get('label', '')} {option.get('description', '')}") for option in chosen):
            labels = "・".join(option["label"] for option in chosen)
            found[text] = f"{question.get('header') or text}: 「{labels}」（メモ: {note.strip()}）"
    return found


def reissued_answers(hook_input: dict[str, Any], state: Path, state_dir: Path, entries: list[dict]) -> dict[str, list[str]]:
    """Each answered ask, or question of one (`<id>:<n>`), that later asks of the same lane withdrew or ask again by
    name, with the notices `ask X（question）→ Y`.
    Its ask is the one the PreToolUse hook bound to the question, the inbox ask that shows the question (as
    `inbox_read.py questions` prints it), or the ask of a
    question hourly_state.py recorded unanswered with the same wording or for this very call (call_records: a
    record of this session made just before it, which no earlier call took)."""
    response = hook_input.get("tool_response")
    if hook_input.get("tool_name") != "AskUserQuestion" or not isinstance(response, dict) or not isinstance(
            response.get("answers"), dict):
        return {}
    answered = set(response["answers"])
    asks = {(str(entry["id"]), frozenset({number})): shown for entry in entries
            if entry.get("kind") == "ask" and entry.get("id") and not inbox_read.backlog_confirmation(entry)
            for number, shown in enumerate(answer_evidence.questions_of(entry), 1) if shown in answered}
    backlog_ids = {entry["id"] for entry in entries if inbox_read.backlog_confirmation(entry) and entry.get("id")}
    path = binding_file(hook_input, state_dir)
    binding = read_json(path) if path is not None and path.is_file() else None
    questions = (hook_input.get("tool_input") or {}).get("questions") or response.get("questions") or []
    for index, refs in (binding.get("parts") or {}).items() if isinstance(binding, dict) else ():
        for ask_id, _, number in (ref.partition(":") for ref in refs):
            if ask_id not in backlog_ids and int(index) < len(questions):
                asks.setdefault((ask_id, frozenset({int(number)} if number else ())), questions[int(index)]["question"])
    seen = {ask_id for ask_id, _ in asks}
    transcript, call = hook_input.get("transcript_path"), hook_input.get("tool_use_id")
    try:
        recorded = list(hourly_state.read(state)["questions"].values())
        mine = [item for item in recorded if item.get("session") == hook_input.get("session_id")]
        this_call = (hourly_state.call_records(mine, Path(transcript), call)
                     if mine and transcript and call and Path(transcript).is_file() else [])
    except (OSError, ValueError):
        recorded, this_call = [], []
    for item in [*this_call, *(item for item in recorded if item.get("question") in answered)]:
        if (item.get("answer") is None and not item.get("withdrawn_at")
                and (ask := hourly_state.question_ask(item, entries)) and ask[0] not in backlog_ids
                and (ask[1] or ask[0] not in seen)):
            asks.setdefault(ask, item["question"])
    found: dict[str, list[str]] = {}
    for (ask_id, numbers), question in asks.items():
        for reissue in inbox_read.reissues(ask_id, entries, numbers):
            for key in [f"{ask_id}:{number}" for number in sorted(numbers)] or [ask_id]:
                found.setdefault(key, []).append(
                    f"ask {ask_id[:8]}（{hourly_state.excerpt(question)}）→ ask {reissue.id[:8]}（{reissue.ts}、"
                    + ("取り下げて出し直した" if reissue.withdrawn else "名指しして同じことを伺った") + "）")
    return found


def record_valid_answers(hook_input: dict[str, Any], entries: list[dict]) -> dict[str, str] | None:
    state_dir = Path(STATE_DIR).expanduser()
    backlog_problems = backlog_answer_problems(hook_input, entries, state_dir)
    reasons = list(backlog_problems.values())
    noted = noted_outward_answers(hook_input, entries)
    if noted:
        reasons.append("外へ出す操作の選択肢に、メモが付いた答えがあります。" + " / ".join(noted.values()) +
                       "。担当へ許可として渡す前に、選択肢とメモの読みを 1 問で確かめてください。"
                       "確かめた答えは hourly_state.py answered --replace-reason-file で記録を置き換えます。")
    reissued = reissued_answers(hook_input, Path(HOURLY_STATE).expanduser(), state_dir, entries)
    if reissued:
        reasons.append("答えた問いの ask を、後から同じ担当の ask が取り下げたか、名指しして同じことを伺っています。"
                       + " / ".join(dict.fromkeys(reason for group in reissued.values() for reason in group)) +
                       "。新しい ask の本文と選択肢を読み、答えが今の問いに合うかを確かめてから記録し、担当へ送ってください。")
    if hook_input.get("tool_name") == "AskUserQuestion":
        try:
            record_call_answers(hook_input, state_dir, entries, set(noted), set(backlog_problems) | set(reissued))
        except ValueError as error:
            reasons.append(str(error))
        except (OSError, KeyError, TypeError) as error:
            print(f"stop_check: ask の回答を記録できません: {error}", file=sys.stderr)
    return {"decision": "block", "reason": " ".join(reasons)} if reasons else None


def deny(reasons: list[str]) -> dict[str, Any] | None:
    if not reasons:
        return None
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": " ".join(reasons)}}


def decide(hook_input: dict, state_dir: str | Path, orca: str = "orca") -> dict[str, str] | None:
    """A Stop hook decision ({"decision": "block", "reason": ...}), or None to let the turn end.

    Damaged or unexpected files, or an Orca CLI that fails, let the turn end: the hook must
    never trap the session.
    """
    if not hook_input.get("session_id"):
        return None
    session = Path(state_dir) / hook_input["session_id"]
    notices: list[str] = []
    pending = [reason for reason in (unread_ask_reason(hook_input.get("cwd"), orca, notices),
                                    hourly_shells.stop_reason(orca, hook_input["session_id"]),
                                    customer_reply_reason(hook_input, orca, session, notices),
                                    delivery_report_reason(hook_input, session),
                                    undelivered_answer_reason(hook_input, notices)) if reason]
    message = {"systemMessage": "\n".join(notices)} if notices else {}
    if hook_input.get("stop_hook_active"):
        try:
            runpy.run_path(str(Path.home() / ".agents/hooks/rule_events.py"))["record_exception"](
                "triage-stop-repeat", "stop_hook_active=true", hook_input,
                ["Stop", "stop_hook_active=true"])
        except Exception:
            pass
        return {"decision": "block", "reason": "\n".join(pending), **message} if pending else message or None
    # Review and live-watch notices block once; pending checks also run on repeated stops.
    reasons = [*pending, watched(session, hook_input.get("transcript_path"))]
    queue = read_json(session / "review-queue.json")
    if isinstance(queue, dict):
        reasons += [unclassed(session, queue), missing_inbox_watch(hook_input.get("cwd"), orca)]
    reasons = [r for r in reasons if r]
    return {"decision": "block", "reason": " ".join(reasons), **message} if reasons else message or None


def reported_keys(report: str, expected: list[str]) -> set[str]:
    found = set(BACKLOG_KEY.findall(report))
    for match in BACKLOG_KEY.finditer(report):
        prefix, _, number = match.group().rpartition("-")
        offset = match.end()
        while part := KEY_SUFFIX.match(report, offset):
            offset = part.end()
            if part[1] not in "〜～~":
                number = part[2]
                found.add(f"{prefix}-{number}")
            if part[1] in "〜～~" or part[3]:
                end = part[3] or part[2]
                found.update(key for key in expected if key.startswith(prefix + "-")
                             and int(number) <= int(key.split("-")[-1]) <= int(end))
                number = end
    return found


HEADING_LINE = customer_reply_queue.HEADING_LINE
BOLD_HEADING_LINE = customer_reply_queue.BOLD_HEADING_LINE
CUSTOMER_REPLY_SUBHEADING = customer_reply_queue.CUSTOMER_REPLY_SUBHEADING
section_heading = customer_reply_queue.section_heading
customer_reply_section = customer_reply_queue.customer_reply_section


def passed_customer_reply_reads(session: Path | None) -> set[str]:
    if session is None:
        return set()
    with suppress(OSError):
        return {line.strip() for line in (session / CUSTOMER_REPLY_PASSED).read_text(encoding="utf-8").splitlines()
                if line.strip()}
    return set()


def record_customer_reply_passed(session: Path | None, read_name: str, passed: set[str]) -> None:
    if session is None or read_name in passed:
        return
    with suppress(OSError):
        session.mkdir(parents=True, exist_ok=True)
        retro.atomic_text(session / CUSTOMER_REPLY_PASSED, "\n".join(sorted(passed | {read_name})) + "\n")


def final_report(hook_input: dict[str, Any]) -> str:
    report = hook_input.get("last_assistant_message")
    if isinstance(report, str):
        return report
    with suppress(OSError, TypeError):
        for entry in reversed(scan_sessions.load_jsonl(hook_input.get("transcript_path", ""))):
            if scan_sessions.is_real_user_message(entry):
                break
            if entry.get("type") == "assistant" and not entry.get("isSidechain"):
                content = scan_sessions.message_of(entry).get("content")
                if isinstance(content, list):
                    report = "\n".join(block["text"] for block in content if isinstance(block, dict)
                                       and block.get("type") == "text" and isinstance(block.get("text"), str))
                    if report.strip():
                        return report
    return ""


def delivery_report_reason(hook_input: dict[str, Any], session: Path) -> str | None:
    if not os.environ.get("ORCA_PANE_KEY"):
        return None
    with suppress(OSError, ValueError, KeyError, TypeError):
        return hourly_delivery.report_reason(hourly_state.DEFAULT_READS.expanduser(), session, final_report(hook_input))
    return None


def customer_reply_reason(hook_input: dict, orca: str, session: Path | None = None,
                          notices: list[str] | None = None) -> str | None:
    pane = os.environ.get("ORCA_PANE_KEY")
    if not pane:
        return None
    root = hourly_state.DEFAULT_READS.expanduser()
    for path in sorted(root.glob("*/customer-reply-candidates.json"), reverse=True):
        if path.parent.is_symlink() or not hourly_state.SAVED_READ.fullmatch(path.parent.name):
            continue
        data = read_json(path)
        if not isinstance(data, dict) or data.get("pane") != pane:
            continue
        keys = data.get("keys")
        if not isinstance(keys, list) or not all(isinstance(key, str) and BACKLOG_KEY.fullmatch(key) for key in keys):
            return None
        break
    else:
        return None
    if not keys and not customer_reply_queue.queue_items_from_document(data) and data.get("backlog_ok") is not False:
        return None
    read_name = path.parent.name
    state_token = customer_reply_queue.passed_state_token(read_name, data)
    passed = passed_customer_reply_reads(session)
    if state_token in passed:
        return None
    try:
        run = hourly_runtime.own_run(orca) or {}
        started_ms = run.get("startedAt") or run.get("scheduledFor")
        if not isinstance(started_ms, (int, float)):
            return None
        read_started = datetime.strptime(read_name.split("-", 1)[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        if read_started.timestamp() + 1 < started_ms / 1000:
            return None
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return None
    try:
        mine, owner = hourly_runtime.cursor_owner(orca)
        if not mine and owner and owner in hourly_runtime.later_runs(orca):
            note = hourly_runtime.later_run_note(owner)
            if notices is not None and note not in notices:
                notices.append(note)
            return None
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        pass
    report = final_report(hook_input)
    first_pass = bool(data.get("asks_first")) and not any(
        token.partition(":")[0] == read_name for token in passed)
    section, scope = customer_reply_section(report)
    reported = reported_keys(section, keys)
    try:
        decisions = lead_decisions.latest(lead_decisions.records(lead_decisions.DEFAULT_LOG.expanduser()))
    except (OSError, ValueError):
        decisions = {}
    run_started = datetime.fromtimestamp(started_ms / 1000, tz=timezone.utc)
    if data.get("run_started_source") != "orca":
        customer_reply_queue.sync_run_started(path, run_started)
    queue_evaluation = customer_reply_queue.evaluate_document(
        data, decisions=decisions, run_started=run_started, report_text=report,
        handoff_exists=customer_reply_queue.live_handoff_lookup(orca), verify_text=first_pass,
    )
    required = (set(customer_reply_queue.report_keys(data, queue_evaluation).listed)
                if data.get("asks_first") else set(keys))
    missing = required - reported
    if missing:
        for key in sorted(required):
            decision = decisions.get(f"customer-reply-exclude:backlog:{key}")
            if (decision and re.match(r"^除外[:：]\s*\S", decision.answer.strip())
                    and (at := scan_sessions.parse_time(decision.decided_at)) and at.timestamp() >= started_ms / 1000):
                required.remove(key)
        missing = required - reported
    reasons: list[str] = []
    if not queue_evaluation.backlog_ok or queue_evaluation.report_blockers:
        report_evaluation = customer_reply_queue.QueueEvaluation(
            tuple(item for item in queue_evaluation.items if not item.excused_by_reported_delay),
            backlog_ok=queue_evaluation.backlog_ok,
        )
        reasons.append(customer_reply_queue.format_pending_message(report_evaluation, path))
    if missing:
        reasons.append("最終報告を1つの発言として書き直してください。"
                       f"「顧客への未返信」に必要な全{len(required)}件: {'、'.join(sorted(required))}。"
                       f"今回の不足: {'、'.join(sorted(missing))}。照合した範囲: {scope}。")
    layout = customer_reply_queue.report_layout_problems(data, queue_evaluation, report) if first_pass else []
    reasons += layout
    if missing or layout or any(map(customer_reply_queue.lacks_report_text, queue_evaluation.report_blockers)):
        reasons.append("最終報告の冒頭には、キューの保存文（回答案、確認待ちの理由・次の担当・途中報告案、"
                       "生成の失敗・繰越の理由）と同じ文字列が必要です。要約や言い換えをせず、"
                       "次のコマンドの出力をそのまま最終発言に記載してください: "
                       + customer_reply_queue.render_command(path))
    if reasons:
        return "\n".join(reasons)
    record_customer_reply_passed(session, state_token, passed)
    return None


def undelivered_answer_reason(hook_input: dict[str, Any], notices: list[str] | None = None) -> str | None:
    session_id = hook_input.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    try:
        entries = hourly_state.inbox_entries()
        if not entries:
            return None
        answers_path = inbox_read.answers_path()
        answer_entries = list(inbox_read.answer_entries(answers_path))
        asks_by_id = {str(entry["id"]): entry for entry in entries
                      if entry.get("kind") == "ask" and entry.get("id") and not inbox_read.is_handoff(entry)}
        if not asks_by_id:
            return None
        withdrawn = inbox_read.withdrawal_times(entries)
        closed_backlog = hourly_state.backlog_closures(entries)
        sending = inbox_read.backlog_sends_in_progress(entries)
        posted = inbox_read.posted_backlog_approvals(entries, withdrawn)
        paired_ids = {key for key, value in asks_by_id.items() if inbox_read.backlog_confirmation_pair(value)}
        paired_ok = inbox_read.recorded_backlog_pairs(answer_entries, paired_ids)
        bindings = ask_state.handoff_bindings((item.decision, item.ask_id) for item in
                                              lead_decisions.handed_off(lead_decisions.HANDED_OFF_LOG.expanduser())
                                              if item.ask_id)
        missing: dict[str, tuple[list[str], list[dict[str, Any]]]] = {}
        reissued_seen: set[str] = set()

        def note_reissued(ref: str, replacements: list[str]) -> None:
            if notices is None or ref in reissued_seen:
                return
            reissued_seen.add(ref)
            notices.append(f"ask {ref} には後続 ask（{'・'.join(replacements)}）があるため、"
                           "旧 ask への配達要求を解除しました。後続 ask を確認してください。")

        state_path = Path(os.environ.get("TRIAGE_HOURLY_STATE") or HOURLY_STATE).expanduser()
        document = read_json(state_path)
        questions = document.get("questions", {}) if isinstance(document, dict) else {}
        paired_to_check: dict[str, list[dict[str, Any]]] = {}
        missing_meta: dict[str, tuple[str | None, str | None]] = {}
        conflicts: dict[str, str] = {}
        recorded = inbox_read.current_answers(answer_entries)
        if isinstance(questions, dict):
            for item in questions.values():
                if (not isinstance(item, dict) or item.get("answer") is None or item.get("withdrawn_at")
                        or not isinstance(item.get("answered_by"), dict)
                        or item["answered_by"].get("session") != session_id):
                    continue
                replaced = item.get("replaced") or []
                required_str = replaced[-1].get("replaced_at") if replaced and isinstance(replaced[-1], dict) else None
                required_at = scan_sessions.parse_time(required_str) if isinstance(required_str, str) else None
                expected_answer = str(item.get("answer") or "").strip() or None
                for ask_id, parts in ask_state.references(item, entries, bindings=bindings):
                    if (ask_id not in asks_by_id or ask_id in withdrawn or ask_id in closed_backlog
                            or inbox_read.backlog_approval_for(sending, ask_id)
                            or inbox_read.backlog_approval_for(posted, ask_id)):
                        continue
                    ask = asks_by_id[ask_id]
                    q_count = len(inbox_read.questions_of(ask))
                    if ask_id in paired_ids:
                        if ask_id in paired_ok:
                            paired_to_check.setdefault(ask_id, []).append(item)
                        continue
                    if parts:
                        target_refs = [f"{ask_id}:{number}" for number in sorted(parts)
                                       if f"{ask_id}:{number}" not in withdrawn]
                    elif q_count > 0:
                        target_refs = [f"{ask_id}:{number}" for number in range(1, q_count + 1)
                                       if f"{ask_id}:{number}" not in withdrawn]
                    else:
                        target_refs = [ask_id]
                    for ref in target_refs:
                        if replacements := hourly_state.reissued_ask_ids(ref, entries):
                            note_reissued(ref, replacements)
                            continue
                        part_num = int(ref.partition(":")[2]) if ":" in ref and ref.partition(":")[2].isdigit() else None
                        part_expected = (hourly_state.extract_part_text(expected_answer, part_num, q_count)
                                         if not parts else expected_answer)
                        sources = inbox_read.answer_parts(ask_id, (part_num,) if part_num else (), recorded)
                        if sources and sources[0].get("how") == inbox_read.HOURLY_CORRECTION:
                            corrected = scan_sessions.parse_time(sources[0].get("ts"))
                            answered = required_at or scan_sessions.parse_time(item.get("answered_at"))
                            item_ref = ref if parts else ask_id
                            if corrected and answered and (corrected > answered or (
                                corrected == answered and (not required_at or sources[0]["id"] != item_ref)
                            )):
                                continue
                        matches, notice = hourly_state.recorded_answer_matches(
                            ask_id, part_num, q_count, expected_answer or "", recorded, is_whole=not parts,
                        )
                        if not matches:
                            for affected in [ref] if parts else target_refs:
                                conflicts[affected] = notice
                        if not hourly_state.ref_delivered(ask_id, ref, answer_entries,
                                                          after=required_at, answer_at=required_str,
                                                          expected_answer=part_expected, q_count=q_count):
                            refs_list, items_list = missing.setdefault(ask_id, ([], []))
                            if ref not in refs_list:
                                refs_list.append(ref)
                            if item not in items_list:
                                items_list.append(item)
                            missing_meta[ref] = (part_expected, required_str)
        latest_recorded: dict[str, dict[str, Any]] = {}
        for record in answer_entries:
            if record.get("how") in inbox_read.SUBSTANTIVE_ANSWERS and isinstance(record.get("id"), str):
                latest_recorded[record["id"]] = record
        for ref, record in latest_recorded.items():
            if record.get("how") not in (inbox_read.HOURLY_ANSWER, inbox_read.HOURLY_CORRECTION):
                continue
            sender = record.get("sender")
            if not isinstance(sender, dict) or sender.get("session") != session_id:
                continue
            ask_id = ref.partition(":")[0]
            if (ask_id not in asks_by_id or ask_id in withdrawn or ref in withdrawn or ask_id in closed_backlog
                    or inbox_read.backlog_approval_for(sending, ask_id)
                    or inbox_read.backlog_approval_for(posted, ask_id)):
                continue
            if ask_id in paired_ids:
                if ask_id in paired_ok:
                    paired_to_check.setdefault(ask_id, [])
                continue
            is_correction = record.get("how") == inbox_read.HOURLY_CORRECTION
            required_str = str(record.get("ts") or "") if is_correction else None
            required_at = scan_sessions.parse_time(required_str) if required_str else None
            expected_answer = str(record.get("note") or "").strip() or None
            q_count = len(inbox_read.questions_of(asks_by_id[ask_id]))
            expanded = ([f"{ask_id}:{number}" for number in range(1, q_count + 1)
                         if f"{ask_id}:{number}" not in withdrawn] if ref == ask_id and q_count > 0 else [ref])
            for target_ref in expanded:
                if replacements := hourly_state.reissued_ask_ids(target_ref, entries):
                    note_reissued(target_ref, replacements)
                    continue
                part_num = int(target_ref.partition(":")[2]) if ":" in target_ref and target_ref.partition(":")[2].isdigit() else None
                sources = inbox_read.answer_parts(ask_id, (part_num,) if part_num else (), recorded)
                if sources and sources[0].get("how") == inbox_read.HOURLY_CORRECTION and sources[0] is not record:
                    continue
                part_expected = (hourly_state.extract_part_text(expected_answer, part_num, q_count)
                                 if ref == ask_id else expected_answer)
                if not hourly_state.ref_delivered(ask_id, target_ref, answer_entries,
                                                  after=required_at, answer_at=required_str,
                                                  expected_answer=part_expected, q_count=q_count):
                    refs_list, _ = missing.setdefault(ask_id, ([], []))
                    if target_ref not in refs_list:
                        refs_list.append(target_ref)
                    missing_meta.setdefault(target_ref, (part_expected, required_str))
        for ask_id, pair_items in paired_to_check.items():
            q_count = len(inbox_read.questions_of(asks_by_id[ask_id]))
            pair_state = hourly_state.recorded_backlog_pair_state(answer_entries, ask_id)
            target_refs = [f"{ask_id}:1", f"{ask_id}:2"]
            for idx, ref in enumerate(target_refs):
                if replacements := hourly_state.reissued_ask_ids(ref, entries):
                    note_reissued(ref, replacements)
                    continue
                if pair_state == "ambiguous_whole_correction":
                    refs_list, items_list = missing.setdefault(ask_id, ([], []))
                    if ref not in refs_list:
                        refs_list.append(ref)
                    for item in pair_items:
                        if item not in items_list:
                            items_list.append(item)
                    continue
                if isinstance(pair_state, tuple):
                    part_note, part_str = pair_state[idx]
                    part_after = scan_sessions.parse_time(part_str) if part_str else None
                else:
                    part_note, part_str, part_after = None, None, None
                if not hourly_state.ref_delivered(ask_id, ref, answer_entries,
                                                  after=part_after, answer_at=part_str,
                                                  expected_answer=part_note, q_count=q_count):
                    refs_list, items_list = missing.setdefault(ask_id, ([], []))
                    if ref not in refs_list:
                        refs_list.append(ref)
                    for item in pair_items:
                        if item not in items_list:
                            items_list.append(item)
                    missing_meta[ref] = (part_note, part_str)
        if notices is not None:
            notices.extend(dict.fromkeys(notice for ref, notice in conflicts.items()
                                         if ref not in missing_meta))
        if not missing:
            return None
        record_failures_doc = read_json(hourly_state.record_failures_path(state_path))
        record_failures = record_failures_doc if isinstance(record_failures_doc, dict) else {}
        send_bin = hourly_state.default_send_bin()
        details = []
        for ask_id, (refs_list, items_list) in missing.items():
            target, environment = hourly_state.ask_delivery_target(asks_by_id[ask_id], items_list)
            recovered_refs: list[str] = []
            recovered_cmds: list[str] = []
            unsent_refs: list[str] = []
            for ref in refs_list:
                rec_cmd = hourly_state.matching_record_failure(
                    record_failures, ask_id, ref, answer_entries,
                    part_text=missing_meta.get(ref, (None, None))[0],
                    replaced_at=missing_meta.get(ref, (None, None))[1],
                    session_id=session_id,
                )
                if rec_cmd:
                    recovered_refs.append(ref)
                    recovered_cmds.append(rec_cmd)
                elif ref in conflicts and not missing_meta.get(ref, (None, None))[1]:
                    details.append(f"{target or '-'} {conflicts[ref]}。登録済みの回答を確認してください")
                else:
                    unsent_refs.append(ref)
            if recovered_refs:
                cmds = " / ".join(dict.fromkeys(recovered_cmds))
                details.append(f"{target or '-'}（ask {','.join(recovered_refs)}、本文送信済み・記録のみ失敗）: "
                               f"再送せず記録を再試行してください: {cmds}")
            if unsent_refs:
                unsent_refs.sort(key=lambda ref: int(ref.partition(":")[2] or 0))
                numbered = len(inbox_read.questions_of(asks_by_id[ask_id])) > 1
                lines = []
                for ref in unsent_refs:
                    note = missing_meta.get(ref, (None, None))[0]
                    if not note:
                        break
                    lines.append(f"{ref.partition(':')[2]}: {note}" if numbered else note)
                if len(lines) != len(unsent_refs):
                    details.append(f"ask {ask_id} の登録済み回答を設問ごとに確認し、訂正してください")
                    continue
                try:
                    path = str(hourly_state.save_delivery_answer(state_path, ask_id, "\n".join(lines)))
                except OSError as error:
                    details.append(f"ask {ask_id} の回答ファイルを保存できません: {error}")
                    continue
                command = [str(send_bin), target or "<作業場>", "--file", path,
                           "--ask", ",".join(unsent_refs), "--answer-file", path]
                if environment:
                    command.extend(["--environment", environment])
                details.append(f"{target or '-'}（ask {','.join(unsent_refs)}）: {shlex.join(command)}")
        return ("このセッションで記録した回答に配達の記録がありません: " + " / ".join(dict.fromkeys(details))
                + "。担当の作業場へ配達または記録復旧してから turn を終了してください。")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def unread_ask_reason(workspace: str | None, orca: str, notices: list[str]) -> str | None:
    if not workspace:
        return None
    try:
        mine, owner = hourly_runtime.cursor_owner(orca)
        if not mine:
            if not owner or os.environ.get("TRIAGE_READ_OFFSET"):
                return None
            if owner in hourly_runtime.later_runs(orca):
                asks = inbox_read.unread_asks(*inbox_read.paths(), mine=inbox_read.Sender.of(Path(workspace)))
                if asks:
                    notices.append(hourly_runtime.later_run_note(owner))
            return None
        asks = inbox_read.unread_asks(*inbox_read.paths(), mine=inbox_read.Sender.of(Path(workspace)))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None
    if not asks:
        return None
    lanes = ", ".join(dict.fromkeys(asks))
    return (f"orca-session-triage: unread ask from {lanes}. Run inbox_read.py read, "
            "handle the question, then ack its NEXT_OFFSET before ending this turn.")


def watched(session: Path, transcript: str | None) -> str | None:
    """Why to stay while an artifact this session published is still watched live, or None.

    Reads only the transcript lines written since the last stop. An Artifact publish whose result has a live
    subscription starts a watch; an ArtifactComments watch-stop result for the same URL, or Claude Code's notice
    that the watch ended on its own, ends it.
    """
    if not transcript:
        return None
    state_file = session / WATCH_STATE
    state = read_json(state_file)
    if not isinstance(state, dict) or state.get("transcript") != transcript:
        state = {}
    stored_offset = state.get("offset")
    offset = stored_offset if isinstance(stored_offset, int) else 0
    stored_watched = state.get("watched")
    kept = stored_watched if isinstance(stored_watched, list) else []
    urls = dict.fromkeys(url for url in kept if isinstance(url, str))
    try:
        with Path(transcript).open("rb") as lines:
            if os.fstat(lines.fileno()).st_size < offset:
                offset, urls = 0, {}
            lines.seek(offset)
            for line in lines:
                if not line.endswith(b"\n"):
                    break  # still being written; read it at the next stop
                offset += len(line)
                if b'"liveSubscription"' in line or b'"unwatch"' in line or b"artifact-watch-lifecycle" in line:
                    follow_watch(line, urls)
    except OSError:
        return None
    try:
        session.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps({"transcript": transcript, "offset": offset, "watched": list(urls)}))
    except OSError:
        pass  # the next stop reads the same lines again
    if not urls:
        return None
    return ("orca-session-triage: a live watch still runs on " + ", ".join(urls) + ". Stop each with the "
            "ArtifactComments tool (action:\"watch\", on:false, url:<that URL>) before ending the turn: a live "
            "watch keeps Orca counting this tab as working, so the hourly run is skipped.")


def follow_watch(line: bytes, urls: dict[str, None]) -> None:
    """Add the URL a publish result starts watching to urls, or drop the one a watch-stop result or notice names."""
    try:
        entry = json.loads(line)
    except ValueError:
        return
    if not isinstance(entry, dict):
        return
    notice = entry.get("attachment")
    if isinstance(notice, dict) and isinstance(notice.get("prompt"), str) and WATCH_LIFECYCLE in notice["prompt"]:
        for url in re.findall(r"Watch on (\S+) ended", notice["prompt"]):
            urls.pop(url, None)
        return
    result = entry.get("toolUseResult")
    if not isinstance(result, dict):
        return
    stopped = result.get("unwatch")
    if isinstance(stopped, dict) and isinstance(stopped.get("url"), str):
        urls.pop(stopped["url"], None)
    elif result.get("liveSubscription") in LIVE_SUBSCRIPTIONS and isinstance(result.get("url"), str):
        urls[result["url"]] = None


def unclassed(session: Path, queue: dict) -> str | None:
    """Why to stay while a row of this scan's review queue has no verdict, or None."""
    queued = {row.get("identity") or row["path"]: row for row in queue.get("rows") or []
              if isinstance(row, dict) and row.get("path")}
    if not queued:
        return None
    result = read_json(session / "review-result.json")
    classed = set()
    if isinstance(result, dict) and result.get("queue_generated_at") == queue.get("generated_at"):
        classed = {identity for row in result.get("rows") or []
                   if isinstance(row, dict) and row.get("class") in VERDICT_CLASSES
                   and (identity := row.get("identity") or row.get("path")) in queued
                   and not scan_sessions.blocked_on_review(queued[identity], row)}
    missing = [path for path in queued if path not in classed]
    if not missing:
        return None
    return (f"orca-session-triage: {len(missing)} row(s) in this scan's review queue have no verdict. "
            f"Invoke the orca-row-classify skill with {session} and act on its verdicts before ending "
            "the turn: " + ", ".join(missing) + ".")


def orca_result(orca: str, *args: str) -> dict:
    out = subprocess.run([orca, *args, "--json"], capture_output=True, text=True, check=True, timeout=15).stdout
    data = json.loads(out)
    return data.get("result", data)


def triage_automations(orca: str, workspace: str) -> list[dict]:
    here = Path(os.path.realpath(workspace))
    return [a for a in orca_result(orca, "automations", "list")["automations"]
            if (a.get("workspaceId") or "").split("::", 1)[-1]
            and here.is_relative_to(os.path.realpath(a["workspaceId"].split("::", 1)[-1]))
            and (a.get("prompt") or "").startswith(TRIAGE_PROMPT)]


def inbox_service_running() -> bool:
    script = Path(__file__).with_name("inbox_watch_service.py")
    result = subprocess.run([sys.executable, str(script), "status"], capture_output=True,
                            text=True, timeout=15)
    return result.returncode == 0


def missing_inbox_watch(workspace: str | None, orca: str) -> str | None:
    if not workspace:
        return None
    try:
        if not triage_automations(orca, workspace) or inbox_service_running():
            return None
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None
    return ("orca-session-triage: the external triage inbox service is not running. "
            "See references/hourly.md for the watch-inbox service status and cutover steps; "
            "do not start another reader of ~/.cache/orca-briefs/offsets/close-done-triage.offset.")


def main(handoffs_dir: Path | None = None) -> int:
    try:
        hook_input = json.load(sys.stdin)
    except ValueError:
        return 0
    orca = os.environ.get("ORCA_CLI_COMMAND", "orca")
    if hook_input.get("hook_event_name") == "PostToolUse":
        try:
            if hook_input.get("tool_name") == "AskUserQuestion" and (hook_input.get("tool_response") or {}).get("answers"):
                with retro.locked(hourly_state.delivery_lock_path()):
                    decision = record_valid_answers(hook_input, hourly_state.inbox_entries())
            else:
                decision = record_valid_answers(hook_input, [])
        except (OSError, AttributeError) as error:
            print(f"stop_check: 回答を記録できません: {error}", file=sys.stderr)
            return 0
        if decision:
            json.dump(decision, sys.stdout, ensure_ascii=False)
        return 0
    if hook_input.get("hook_event_name") == "PreToolUse":
        try:
            decision = question_decision(hook_input, orca, Path(STATE_DIR).expanduser(), handoffs_dir)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            decision = None
        if decision:
            json.dump(decision, sys.stdout, ensure_ascii=False)
        return 0
    decision = decide(hook_input, str(Path(STATE_DIR).expanduser()), orca)
    if decision:
        json.dump(decision, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
