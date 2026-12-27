#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Recheck finished PR worktrees, then close their tabs and remove them through Orca."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
import json
import importlib
import os
from pathlib import Path
import selectors
import shlex
import sqlite3
import subprocess
import sys
import time

import aged_waits
import close_tabs
from harness_github import use_harness_account
import inbox_read
import merged_pr_head
import rm_check
import scan_sessions
from worktree_notes import keep_note

IDLE = timedelta(minutes=5)
REMOTE_PYTHON = ("uv", "run", "--offline", "--no-project", "--no-config", "--python", ">=3.12", "python")
Owner = Callable[[dict], None]
_NEEDS_ARCHIVE: dict[tuple[str, str], bool] = {}
_NEEDS_LOCAL_DEPS: set[tuple[str, str]] = set()
KEEP_RECHECK_SECONDS = 6 * 60 * 60


class CheckoutChanges(ValueError):
    pass


def checkout_snapshot(row: dict, timeout: float) -> dict | None:
    command = ["git", "--no-optional-locks", "-C", row["path"], "-c", "core.quotePath=true",
               "status", "--porcelain=v2", "--branch", "--untracked-files=all", "--ignore-submodules=none"]
    if environment := row.get("environment"):
        command = ssh_command(environment, shlex.join(command))
    try:
        status = subprocess.run(command, capture_output=True, text=True, errors="backslashreplace",
                                check=True, timeout=min(15, timeout)).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return None
    head = status[0].removeprefix("# branch.oid ") if status else ""
    if not scan_sessions.COMMIT_OID.fullmatch(head):
        return None
    pr = row.get("pr") or {}
    return {"identity": row["orca_identity"], "head": head, "status": status[1:],
            "unpushed": (row.get("git") or {}).get("unpushed"),
            "pr": {key: pr.get(key) for key in ("repository", "number", "state", "head_oid")}}


def cleanup_with_previous_keep(row: dict, args: argparse.Namespace, host: close_tabs.OrcaTabs,
                               label: str, previous: dict, deadline: float) -> dict:
    snapshot = checkout_snapshot(row, max(0.001, deadline - time.monotonic()))
    at, reason = previous.get("checked_at"), previous.get("reason")
    if (snapshot is not None and snapshot == previous.get("snapshot") and isinstance(at, (int, float))
            and 0 <= time.time() - at < KEEP_RECHECK_SECONDS and isinstance(reason, str)):
        print(f"{label}: WORKTREE KEPT -> {reason}（前回と同じ・再検査省略）", flush=True)
        return previous
    result: dict = {}

    def remember_keep(reason: str) -> None:
        remaining = deadline - time.monotonic()
        if snapshot is not None and remaining > 0 and checkout_snapshot(row, remaining) == snapshot:
            result.update(snapshot=snapshot, reason=reason, checked_at=time.time())

    deadline_at = time.time() + max(0, deadline - time.monotonic())
    cleanup(row, args, host, label=label, remember_keep=remember_keep, deadline_at=deadline_at)
    return result


def completed_pr(row: dict) -> bool:
    return (row.get("pr") or {}).get("state") in ("MERGED", "CLOSED")


def removable_finished(row: dict) -> bool:
    """A finished non-PR checkout with no agent tab that close-finished may remove after rm_check clears it."""
    if ((row.get("verdict") or {}).get("class") or row["class"]) != "finished":
        return False
    if (row.get("pr") or {}).get("state") == "OPEN":
        return False
    return (not row.get("agents")
            and not any(term.get("agent") for term in row.get("terminals") or [])
            and not row.get("claude_sessions"))


def reported_pr(text: object, repo: object) -> str | None:
    matches = {(owner.casefold(), number) for owner, number in scan_sessions.PR_URL.findall(str(text or ""))
               if scan_sessions.SLUG.fullmatch(owner) and (not repo or owner.casefold() == str(repo).casefold())}
    if len(matches) == 1:
        owner, number = matches.pop()
        return f"https://github.com/{owner}/pull/{number}"
    return None


def pending(row: dict, done_handle: str | None) -> str | None:
    aged = bool(row.get("aged_wait"))
    if not aged and (reason := scan_sessions.removal_blocker(row)):
        return reason
    if keep_note(row.get("comment")):
        return "Orca のコメントで保持が指定されている"
    verdict = row.get("verdict") or {}
    state = verdict.get("class") or row["class"]
    waits = (state in ("blocked", "waiting", "in_progress", "working") or verdict.get("needs_user")
             or row.get("marker_question") or (row.get("claude") or {}).get("pending_questions")
             or any(not request.get("answered_in_chat_later") for session in row.get("codex") or []
                    for request in session.get("pending_requests") or []))
    if (waits and not aged
            or row.get("prompt_waiting") or row.get("codex_updates")
            or row.get("queued_input") or row.get("lost_schedules") or row.get("stop")
            or row.get("screen_progress") or row.get("unread_mail") or row.get("processes")
            or row.get("claude_sessions") and any(s.get("waitingFor") for s in row["claude_sessions"])
            or any(a.get("state") != "done" for a in row.get("agents") or [])):
        return "作業中・待機中・未解決の入力がある"
    if state not in ("finished", "unsure", "unstarted") and not done_handle and not aged:
        return f"作業の終了を確認できない（{state}）"
    cards = row.get("done_cards") or []
    if any(card.get("draft") or card.get("composer_empty") is False for card in cards) or row.get("draft_tabs"):
        return "未送信の入力"
    if done_handle and not any(card.get("handle") == done_handle and not card.get("interrupted") for card in cards):
        return "報告元の端末が Done と照合できない"
    if any(card.get("interrupted") for card in cards):
        return "中断されたタブがある"
    return None


def check_host(environment: str) -> str:
    config = Path.home() / ".cache/orca-briefs/remote-inboxes.json"
    if config.exists():
        hosts = json.loads(config.read_text()).get("hosts") or {}
        matching = [item["ssh_target"] for name, item in hosts.items()
                    if environment in (name, str(item.get("report_host") or "").casefold().removesuffix(".local"))]
        if len(matching) == 1:
            return matching[0]
    return environment


def ssh_command(environment: str, remote_command: str) -> list[str]:
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", check_host(environment), remote_command]


@contextmanager
def hold_delivery(command: list[str], row: dict, lock_environment: str | None,
                  orca: str, authorize: Callable[[], None] | None = None) -> Generator[Owner, None, None]:
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        incoming, outgoing = process.stdin, process.stdout
        assert incoming is not None and outgoing is not None

        def read(timeout: int) -> dict:
            with selectors.DefaultSelector() as ready:
                ready.register(outgoing, selectors.EVENT_READ)
                if ready.select(timeout):
                    reply = outgoing.readline()
                    if reply:
                        return json.loads(reply)
            raise RuntimeError("配信ロックを保持するプロセスから応答がない")

        def send(request: dict) -> None:
            incoming.write((json.dumps(request) + "\n").encode())
            incoming.flush()

        def request(operation: dict) -> None:
            send(operation)
            timeout = 330 if operation.get("action") == "remove" else 75
            reply = read(timeout)
            while reply.get("checkpoint") == "board":
                if authorize is None:
                    raise RuntimeError("ボードの再照合に対応していない処理です")
                try:
                    authorize()
                except (ImportError, OSError, ValueError, sqlite3.Error) as error:
                    send({"ok": False, "error": str(error)})
                else:
                    send({"ok": True})
                reply = read(timeout)
            if reply.get("ok") is not True:
                reason = reply.get("error") or "対象 Mac の操作を確認できない"
                if reply.get("checkout_changes") is True:
                    raise CheckoutChanges(reason)
                raise ValueError(reason)

        try:
            send({"row": row, "lock_environment": lock_environment, "orca": orca,
                  "board_checkpoint": authorize is not None})
            ready = read(30)
            if ready.get("ready") is not True:
                raise RuntimeError("配信ロックを確認できない")
            if authorize is not None and ready.get("board_checkpoint") is not True:
                raise RuntimeError("対象 Mac でボードを再照合できない")
            yield request
        finally:
            try:
                incoming.close()
            except BrokenPipeError:
                pass
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


@contextmanager
def delivery_lock(row: dict, orca: str, authorize: Callable[[], None]) -> Generator[Owner, None, None]:
    environment = row.get("environment")
    target = {key: row[key] for key in ("path", "orca_identity", "scanned_at", "aged_wait") if key in row}
    with ExitStack() as locks:
        local = locks.enter_context(hold_delivery([sys.executable, __file__, "--serve"], target, environment, orca,
                                                  authorize))
        if environment:
            remote = ("exec " + shlex.join(REMOTE_PYTHON)
                      + ' "$HOME/.agents/skills/orca-session-triage/scripts/pr_cleanup.py" --serve')
            command = ssh_command(environment, "zsh -lc " + shlex.quote(remote))
            paired = locks.enter_context(hold_delivery(command, target, None, "orca", authorize))

            def request(operation: dict) -> None:
                local({"action": "ping"})
                paired(operation)

            yield request
        else:
            yield local


def run_check(row: dict, *options: str) -> dict:
    path = row["path"]
    check = ["--worktree", path, *options]
    if environment := row.get("environment"):
        command = ssh_command(environment, "zsh -l -s")
        script = ("exec " + shlex.join(REMOTE_PYTHON)
                  + ' "$HOME/.agents/skills/orca-session-triage/scripts/rm_check.py" ' + shlex.join(check) + "\n")
        output = subprocess.run(command, input=script, capture_output=True, text=True, timeout=240)
    else:
        output = subprocess.run([sys.executable, rm_check.__file__, *check],
                                capture_output=True, text=True, timeout=240)
    if output.returncode not in (0, 1):
        raise RuntimeError(f"rm_check で確認できない（{(output.stderr or output.stdout).strip()[:400]}）")
    start = output.stdout.find("{\n")
    result = json.loads(output.stdout[start:]) if start >= 0 else {}
    if result.get("worktree") != path:
        raise ValueError("rm_check の結果を作業場と照合できない")
    return result


def check_checkout(row: dict, pr: dict | None, handles: set[str], expected_repo: str | None, *,
                   archive_scratch: bool = False, hourly_local_deps: bool = False, detach_local_deps: bool = False,
                   deadline_at: float | None = None) -> str:
    pr_head = pr["headRefOid"] if pr is not None else ""
    pr_args = ("--base" if pr["state"] == "CLOSED" else "--pr-head", pr_head) if pr is not None else ()
    if row.get("aged_wait"):
        pr_args = ("--base", aged_waits.DEFAULT_BRANCH)
    hourly_local_deps = hourly_local_deps and pr is not None and pr["state"] in {"MERGED", "CLOSED"}
    options = ["--since", row["scanned_at"], "--check-paused-holds",
               *(["--hourly-local-deps"] if hourly_local_deps else []),
               *(["--detach-nested"] if hourly_local_deps and detach_local_deps else []),
               *(["--archive-scratch"] if archive_scratch else []), *pr_args,
               *(["--cleanup-deadline", str(deadline_at)] if deadline_at is not None else [])]
    result = run_check(row, *options)
    blockers = result.get("blockers")
    processes = result.get("processes")
    if not isinstance(blockers, list) or not isinstance(processes, list):
        raise ValueError("。".join(result.get("reasons") or ["rm_check の結果を確認できない"]))
    plan_nested = (hourly_local_deps and not detach_local_deps
                   and result.get("hourly_local_deps_ready") is True)
    if plan_nested:
        blockers = [reason for reason in blockers if not reason.startswith(rm_check.NESTED_READY)]
    live_workers = [item for item in processes if item.get("in_orca_tab") and not item.get("idle_tab")]
    stripped_tab = bool(handles and live_workers and all(item.get("tab") in handles for item in live_workers))
    if stripped_tab:
        blockers = [reason for reason in blockers if not reason.startswith(rm_check.TAB_PROCESS_BLOCKER)]
    review = result.get("review") or []
    records = result.get("records") or []
    held = result.get("held") or []
    record_paths = {item.get("path") for item in records if isinstance(item, dict) and item.get("path")}
    review_paths = {entry.rpartition(" (")[0] or entry for entry in review if isinstance(entry, str)}
    # The removal runs with --archive-scratch, which moves records aside and backs up these settings.
    settings = {item.get("path") for item in held if isinstance(item, dict) and item.get("backup")}
    only_records = (bool(review) and len(held) == len(settings) and len(review_paths) == len(review)
                    and review_paths.issubset(record_paths | settings))
    review_blocks = bool(review) if archive_scratch else (bool(review) and not only_records)
    if blockers or review_blocks or result.get("containers") or result.get("automation_blocker"):
        reasons = blockers or [
            reason for reason in (result.get("reasons") or [])
            if not (stripped_tab and reason.startswith(rm_check.TAB_PROCESS_BLOCKER))
            and not (not archive_scratch and reason.startswith(rm_check.ARCHIVE_RECORD_REASON))
            and not (plan_nested and reason.startswith(rm_check.NESTED_READY))
        ] or ["確認が必要なファイルまたはコンテナがある"]
        if blockers and all(rm_check.uncommitted_blocker(reason) for reason in blockers):
            raise CheckoutChanges("。".join(reasons))
        raise ValueError("。".join(reasons))
    if result.get("ok") is not True and not (plan_nested or stripped_tab or (not archive_scratch and only_records)):
        raise ValueError("rm_check が削除を許可していない")
    checkout = result.get("checkout") or {}
    if expected_repo and str(checkout.get("github") or "").casefold() != expected_repo.casefold():
        raise ValueError("完了報告の PR と Git の origin が一致しない")
    head = checkout.get("head") or ""
    if not scan_sessions.COMMIT_OID.fullmatch(head):
        raise ValueError("作業場の HEAD を確認できない")
    if checkout.get("unpushed") != 0 and (not pr_head or head != pr_head):
        raise ValueError("未 push のコミットを確認できないか、未 push のコミットがある")
    key = row["path"], head
    if not archive_scratch:
        _NEEDS_ARCHIVE[key] = only_records
    else:
        _NEEDS_ARCHIVE.pop(key, None)
    if plan_nested:
        _NEEDS_LOCAL_DEPS.add(key)
    else:
        _NEEDS_LOCAL_DEPS.discard(key)
    return head


def print_worktree_kept(args: argparse.Namespace, label: str, reason: str) -> None:
    if getattr(args, "close_finished", False) and reason.startswith(scan_sessions.BOARD_CLEANUP_REASONS):
        print(f"{label}: {reason}", file=sys.stderr)
    else:
        print(f"{label}: WORKTREE KEPT -> {reason}", flush=True)


def cleanup(row: dict, args: argparse.Namespace, host: close_tabs.OrcaTabs, *, label: str | None = None,
            remember_keep: Callable[[str], None] | None = None, deadline_at: float | None = None) -> bool:
    """Check the worktree and return whether its done report can be acknowledged."""
    display = label or scan_sessions.row_name(row)
    try:
        if args.cleanup_preview:
            return cleanup_locked(row, args, host, label=display, remember_keep=remember_keep)
        if reason := pending(row, getattr(args, "done_handle", None)):
            print_worktree_kept(args, display, reason)
            return True
        def authorize() -> None:
            scan_sessions.check_board_cleanup(row, args.state_file.expanduser())

        with delivery_lock(row, host.orca, authorize) as owner:
            return cleanup_locked(row, args, host, owner, label=display, remember_keep=remember_keep,
                                  deadline_at=deadline_at)
    except (ImportError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print_worktree_kept(args, display, str(error))
        return False


def verify_completion_basis(row: dict, live_comment: str | None, *, require_basis: bool,
                            inbox: Path | None = None, answers_file: Path | None = None) -> bool:
    if scan_sessions.NOT_COMPLETED_COMMENT.search(live_comment or ""):
        raise ValueError("Orca のコメントが未完了を示している")
    if inbox is not None:
        reports = scan_sessions.inbox_reports(inbox, answers_file) if inbox.exists() else {}
        refreshed = scan_sessions.with_inbox([{k: v for k, v in row.items() if k != "inbox"}], reports)[0]
        has_done = scan_sessions.done_report_matches_row(refreshed)
    else:
        has_done = scan_sessions.done_report_matches_row(row)
    if require_basis and not (scan_sessions.completed_comment(live_comment) or has_done):
        raise ValueError("作業場の完了報告または完了コメントを再確認できない")
    return has_done


def cleanup_locked(row: dict, args: argparse.Namespace, host: close_tabs.OrcaTabs, owner: Owner | None = None, *,
                   label: str | None = None, remember_keep: Callable[[str], None] | None = None,
                   deadline_at: float | None = None) -> bool:
    name = label or scan_sessions.row_name(row)
    environment, path = row.get("environment"), row["path"]
    inbox, projects = Path(args.inbox).expanduser(), Path(args.claude_projects).expanduser()
    caller = close_tabs.Caller.from_environment()
    done_handle = getattr(args, "done_handle", None)
    preview = getattr(args, "cleanup_preview", False)
    receipt = getattr(args, "done_cleanup_receipt", None)
    deadline = {"deadline_at": deadline_at} if deadline_at is not None else {}

    def close(handle: str) -> None:
        assert owner is not None
        rm_check.require_cleanup_time(deadline_at)
        owner({"action": "close", "handle": handle, **deadline})

    def check_pending() -> dict:
        fresh, = scan_sessions.with_cleanup_constraints(
            [dict(row)], args.state_file.expanduser(), args.decisions_file.expanduser(),
            entries=inbox_read.inbox_entries(inbox) if inbox.exists() else [],
            answers_file=Path(args.ask_answers).expanduser())
        if reason := pending(fresh, done_handle):
            raise ValueError(reason)
        if args.from_file and (reasons := close_tabs.drift_holds(
                rm_check.scan_topic_blockers(Path(args.from_file)), fresh)):
            raise ValueError("。".join(reasons))
        if any(change.state in ("working", "waiting", "blocked") for change in host.agent_changes(environment, path)):
            raise ValueError("Orca のエージェントが作業中または回答待ち")
        return fresh

    def workspace() -> dict:
        result = host.run(environment, "worktree", "show", "--worktree", selector)["worktree"]
        if (result.get("path") != path or (result.get("identity") or {}).get("key") != row["orca_identity"]
                or result.get("isMainWorktree") or keep_note(result.get("comment"))):
            raise ValueError("作業場の識別子または保持指定が変わった")
        if row.get("aged_wait") and aged_waits.kept_by_comment(result.get("comment")):
            raise ValueError("作業場のコメントが保持を指定している")
        return result

    try:
        reported = scan_sessions.PR_URL.fullmatch(getattr(args, "done_pr", None) or "") if done_handle else None
        from_report = not completed_pr(row) and reported is not None
        aged = not done_handle and bool(row.get("aged_wait"))
        no_pr_finished = not done_handle and not completed_pr(row) and (aged or removable_finished(row))
        if not completed_pr(row) and not from_report and not no_pr_finished:
            raise ValueError("終了した PR を確認できない")
        if reason := pending(row, done_handle):
            raise ValueError(reason)
        if not row.get("orca_identity"):
            raise ValueError("走査に Orca の作業場識別子がない")
        selector = f"identity:{row['orca_identity']}"
        live_workspace = workspace()
        pr: dict | None = None
        gh_args: tuple[str, ...] = ()
        repo: str | None = None
        if not no_pr_finished:
            scanned_pr = row.get("pr") or {}
            repo = scanned_pr.get("repository") or scan_sessions.github_of(row)
            if from_report:
                assert reported is not None
                if repo and reported[1].casefold() != repo.casefold():
                    raise ValueError("完了報告の PR と作業場のリポジトリが一致しない")
                repo = reported[1]
                number = reported[2]
            else:
                number = str(scanned_pr["number"])
            if not repo or not scan_sessions.SLUG.fullmatch(repo):
                raise ValueError("GitHub リポジトリを確認できない")
            gh_args = ("pr", "view", number, "--repo", repo, "--json", "state,headRefOid,headRefName")
            pr = merged_pr_head.gh_json(*gh_args)
            if pr.get("state") not in (("MERGED",) if done_handle else ("MERGED", "CLOSED")):
                raise ValueError("GitHub で PR の終了を確認できない")
            if not scan_sessions.COMMIT_OID.fullmatch(pr.get("headRefOid") or ""):
                raise ValueError("GitHub で PR の head を確認できない")
            if from_report and live_workspace.get("head") != pr["headRefOid"]:
                branch = str(live_workspace.get("branch") or "").removeprefix("refs/heads/")
                if not branch or branch != pr.get("headRefName"):
                    raise ValueError("完了報告の PR と作業場のブランチが一致しない")

        def check_closed_pr() -> None:
            if pr is not None and pr["state"] == "CLOSED" and merged_pr_head.gh_json(*gh_args) != pr:
                raise ValueError("GitHub で PR の状態または head が変わった")

        live = host.terminals(environment, path)
        handles = {handle for tab in live if isinstance(handle := tab.get("handle"), str) and handle}
        fresh = check_pending()
        require_basis = no_pr_finished and bool(row.get("completed_without_agent"))
        answers_path = Path(args.ask_answers).expanduser()
        has_done_report = False
        if no_pr_finished:
            has_done_report = verify_completion_basis(fresh, live_workspace.get("comment"),
                                                      require_basis=require_basis, inbox=inbox,
                                                      answers_file=answers_path)
        if aged and not fresh.get("aged_wait"):
            raise ValueError("7 日より前の回答待ちではなくなった")
        cards = {card.get("handle") for card in fresh.get("done_cards") or []}
        if aged:
            cards.update((fresh.get("cleanup_before_questions") or {}).get("closable") or [])
        candidates = set(scan_sessions.close_candidates(fresh)) | cards
        if len(handles) != len(live) or handles - candidates or (done_handle and done_handle not in handles):
            raise ValueError("終了を確認できない端末が残っている")
        if caller.handle in handles or (caller.pane and any(
                close_tabs.hourly_runtime.pane_key(tab) == caller.pane for tab in live)):
            raise ValueError("実行中のタブがある")
        started = scan_sessions.parse_time(row["scanned_at"])
        if started is None:
            raise ValueError("走査時刻を確認できない")
        activity_since = min(started, datetime.now(timezone.utc) - IDLE)
        tab_row = {**fresh, "scanned_at": activity_since.isoformat()}
        if moved := close_tabs.moved_after_scan(tab_row, host, projects, inbox, caller):
            raise ValueError(f"直近のアクティビティ（{moved[-1].what}）")
        expected_repo = repo if from_report else None
        plan_local_deps = preview or bool(getattr(args, "close_finished", False))
        head = (check_checkout(row, pr, handles, expected_repo, hourly_local_deps=plan_local_deps)
                if handles or preview else None)
        for dry_run in (True,) if preview else (True, False):
            if handles and not dry_run and check_checkout(
                    row, pr, handles, expected_repo, hourly_local_deps=plan_local_deps) != head:
                raise ValueError("タブを閉じる前に HEAD が変わった")
            for handle in sorted(handles):
                check_pending()
                if not dry_run:
                    check_closed_pr()
                ok, message = close_tabs.close_one([tab_row], handle, host, projects, inbox, caller,
                                                   args.state_file.expanduser(), unattended=True, preview=dry_run,
                                                   close=close if owner else None)
                if not ok:
                    reason = message.partition(" -> ")[2] or message
                    if reason.startswith(scan_sessions.RUN_LOOKUP_FAILED) or ": NOT CLOSED -> " in message:
                        raise RuntimeError(reason)
                    raise ValueError(reason)
                if not dry_run:
                    print(f"{name}: {message}", flush=True)
        if preview:
            ready = "LOCAL-DEPS READY (hourly)" if (path, head) in _NEEDS_LOCAL_DEPS else "WORKTREE READY"
            print(f"{name}: {ready}", flush=True)
            return True
        latest = check_pending()
        if aged and not latest.get("aged_wait"):
            raise ValueError("7 日より前の回答待ちではなくなった")
        check_closed_pr()
        current_workspace = workspace()
        current_head = current_workspace.get("head")
        if no_pr_finished:
            has_done_report = verify_completion_basis(fresh, current_workspace.get("comment"),
                                                      require_basis=require_basis, inbox=inbox,
                                                      answers_file=answers_path)
        if (head is not None and current_head != head) or host.terminals(environment, path):
            raise ValueError("HEAD が変わったか端末が残っている")
        assert owner is not None
        if aged:
            rm_check.require_cleanup_time(deadline_at)
            head = check_checkout(row, None, set(), None)
            if head != current_head:
                raise ValueError("HEAD が変わったか端末が残っている")
            listed = aged_waits.record(latest, head, args.state_file.expanduser(), datetime.now(timezone.utc))
            print(f"{name}: WORKTREE LISTED -> {listed}", flush=True)
        if receipt:
            scan_sessions.write_json_atomically(receipt, {"path": path, "environment": environment})
        try:
            rm_check.require_cleanup_time(deadline_at)
            payload: dict[str, object] = {"action": "remove", "pr": pr, "head": current_head,
                                          "expected_repo": expected_repo, **deadline}
            if plan_local_deps:
                payload["hourly_local_deps"] = True
            if no_pr_finished:
                payload["require_completion_basis"] = require_basis
                payload["has_done_report"] = has_done_report
            owner(payload)
        except ValueError as error:
            if receipt:
                receipt.unlink(missing_ok=True)
            raise error
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"{name}: WORKTREE UNCONFIRMED -> {error}", flush=True)
            return False
    except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError, RuntimeError, KeyError, TypeError) as error:
        detail = getattr(error, "stderr", None) or str(error)
        reason = " ".join(str(detail).split())[:600]
        print_worktree_kept(args, name, reason)
        if remember_keep and isinstance(error, CheckoutChanges):
            remember_keep(reason)
        return isinstance(error, (ValueError, KeyError, TypeError)) and not isinstance(error, json.JSONDecodeError)
    return confirm_removal(row, host.orca, label=name)


def confirm_removal(row: dict, orca: str, *, label: str | None = None) -> bool:
    name = label or scan_sessions.row_name(row)
    try:
        where = () if row.get("environment") else ("--orca", orca)
        result = run_check(row, "--confirm-gone", *where)
        if result.get("gone") is not True or result.get("in_orca") is not False or result.get("on_disk") is not False:
            raise ValueError(f"Orca={result.get('in_orca')}, ディスク={result.get('on_disk')}")
        print(f"{name}: WORKTREE REMOVED (in_orca=false, on_disk=false)", flush=True)
        return True
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"{name}: WORKTREE UNCONFIRMED -> {error}", flush=True)
        return False


def remove_locked(row: dict, host: close_tabs.OrcaTabs, selector: str, operation: dict, *,
                  authorize: Callable[[], None] | None = None) -> None:
    path = row["path"]
    pr = operation.get("pr")
    expected_repo = operation.get("expected_repo")
    deadline_at = operation.get("deadline_at")
    hourly_local_deps = operation.get("hourly_local_deps") is True
    rm_check.require_cleanup_time(deadline_at)
    checked = check_checkout(row, pr, set(), expected_repo, hourly_local_deps=hourly_local_deps)
    if checked != operation["head"] or host.terminals(None, path):
        _NEEDS_ARCHIVE.pop((path, checked), None)
        _NEEDS_LOCAL_DEPS.discard((path, checked))
        raise ValueError("HEAD が変わったか端末が残っている")
    if _NEEDS_ARCHIVE.pop((path, checked), False):
        rm_check.require_cleanup_time(deadline_at)
        if authorize is not None:
            authorize()
        rm_check.require_cleanup_time(deadline_at)
        checked = check_checkout(row, pr, set(), expected_repo, archive_scratch=True,
                                 hourly_local_deps=hourly_local_deps, deadline_at=deadline_at)
        if checked != operation["head"] or host.terminals(None, path):
            raise ValueError("HEAD が変わったか端末が残っている")
    if (path, checked) in _NEEDS_LOCAL_DEPS:
        _NEEDS_LOCAL_DEPS.discard((path, checked))
        rm_check.require_cleanup_time(deadline_at)
        if authorize is not None:
            authorize()
        checked = check_checkout(row, pr, set(), expected_repo, hourly_local_deps=True,
                                 detach_local_deps=True, deadline_at=deadline_at)
    if checked != operation["head"] or host.terminals(None, path):
        raise ValueError("HEAD が変わったか端末が残っている")
    if authorize is not None:
        authorize()
    status = rm_check.git(path, "status", "--porcelain", "-z")
    if status.returncode or any(entry for entry in status.stdout.split("\0") if entry
                                and (not entry.startswith("?? ")
                                     or not rm_check.holds_only_bytecode(Path(path) / entry[3:]))):
        raise ValueError("削除直前に Git の変更を検出した")
    if rm_check.git(path, "rev-parse", "HEAD").stdout.strip() != checked:
        raise ValueError("削除直前に HEAD が変わった")
    rm_check.require_cleanup_time(deadline_at)
    try:
        host.run(None, "worktree", "rm", "--worktree", selector)
    except (RuntimeError, subprocess.TimeoutExpired):
        pass


def _has_paused_hold(record: object, path: str) -> bool:
    read_state = getattr(record, "read_state", None)
    phases = getattr(record, "PAUSED_HOLD_PHASES", None)
    if callable(read_state) and phases is not None:
        state = read_state()
        attempts = state.get("attempts", {}) if isinstance(state, dict) else {}
        return any(
            isinstance(entry, dict) and entry.get("worktree") == path
            and (entry.get("resources", {}).get("hold_pause") or {}).get("phase") in phases
            for entry in attempts.values()
        )
    return bool(getattr(record, "worktree_has_paused_hold")(path))


def serve() -> None:
    configuration = json.loads(sys.stdin.readline())
    row = configuration["row"]
    path = row["path"]
    selector = f"identity:{row['orca_identity']}"
    host = close_tabs.OrcaTabs(configuration["orca"])
    bin_dir = Path(os.environ.get("ORCA_BRIEFS_BIN") or "~/.local/share/eotel-harness/current/bin").expanduser()
    sys.path.insert(0, str(bin_dir))
    importlib.import_module("release_context").configure()
    os.environ.pop("ORCA_ENVIRONMENT", None)
    os.environ.pop("ORCA_PAIRING_CODE", None)
    lane_guard = importlib.import_module("lane_guard")
    record = importlib.import_module("orchestration_record")

    def authorize() -> None:
        if configuration.get("board_checkpoint") is True:
            print(json.dumps({"checkpoint": "board"}), flush=True)
            line = sys.stdin.readline()
            reply = json.loads(line) if line else {}
            if reply.get("ok") is not True:
                raise ValueError(reply.get("error") or "ボードの再照合を確認できない")

    with lane_guard.delivery_lock(path, configuration["lock_environment"]):
        print(json.dumps({"ready": True, "board_checkpoint": True}), flush=True)
        for line in sys.stdin:
            operation = json.loads(line)
            try:
                action = operation["action"]
                if action == "ping":
                    print(json.dumps({"ok": True}), flush=True)
                    continue
                deadline_at = operation.get("deadline_at")
                rm_check.require_cleanup_time(deadline_at)
                if _has_paused_hold(record, path):
                    raise ValueError("Codex の外部イベント待ちの再開情報があります")
                current = host.run(None, "worktree", "show", "--worktree", selector)["worktree"]
                if (current.get("path") != path or current.get("isMainWorktree") or keep_note(current.get("comment"))
                        or (current.get("identity") or {}).get("key") != row["orca_identity"]):
                    raise ValueError("作業場の識別子または保持指定が変わった")
                handles = {item.get("handle") for item in host.terminals(None, path)}
                if action == "close":
                    if operation["handle"] not in handles:
                        raise ValueError("端末が走査時と一致しない")
                    if blocker := scan_sessions.coordinator_close_blocker(host.orca, None, operation["handle"]):
                        raise ValueError(blocker)
                    if (None, operation["handle"]) in scan_sessions.active_holds(datetime.now(timezone.utc)):
                        raise ValueError("保留中のタブ")
                    if _has_paused_hold(record, path):
                        raise ValueError("Codex の外部イベント待ちの再開情報があります")
                    authorize()
                    rm_check.require_cleanup_time(deadline_at)
                    host.close(None, operation["handle"])
                elif action == "remove":
                    if "require_completion_basis" in operation:
                        live_comment = current.get("comment")
                        if scan_sessions.NOT_COMPLETED_COMMENT.search(live_comment or ""):
                            raise ValueError("Orca のコメントが未完了を示している")
                        if (operation.get("require_completion_basis")
                                and not (scan_sessions.completed_comment(live_comment)
                                         or operation.get("has_done_report"))):
                            raise ValueError("作業場の完了報告または完了コメントを再確認できない")
                    if handles or current.get("head") != operation["head"]:
                        raise ValueError("HEAD が変わったか端末が残っている")
                    remove_locked(row, host, selector, operation, authorize=authorize)
                else:
                    raise ValueError("不明な片付け操作")
                print(json.dumps({"ok": True}), flush=True)
            except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as error:
                print(json.dumps({"ok": False, "error": str(error),
                                  "checkout_changes": isinstance(error, CheckoutChanges)},
                                 ensure_ascii=False), flush=True)


if __name__ == "__main__":
    use_harness_account()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", action="store_true", required=True, help="serve cleanup requests under the delivery lock")
    parser.parse_args()
    serve()
