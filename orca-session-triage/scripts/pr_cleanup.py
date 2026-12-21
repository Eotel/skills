"""Recheck finished PR worktrees, then close their tabs and remove them through Orca."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import json
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys

import close_tabs
import inbox_read
import merged_pr_head
import rm_check
import scan_sessions
from worktree_notes import keep_note

IDLE = timedelta(minutes=5)


def completed_pr(row: dict) -> bool:
    return (row.get("pr") or {}).get("state") in ("MERGED", "CLOSED")


def reported_pr(text: object, repo: object) -> str | None:
    matches = {(owner.casefold(), number) for owner, number in scan_sessions.PR_URL.findall(str(text or ""))
               if scan_sessions.SLUG.fullmatch(owner) and (not repo or owner.casefold() == str(repo).casefold())}
    if len(matches) == 1:
        owner, number = matches.pop()
        return f"https://github.com/{owner}/pull/{number}"
    return None


def pending(row: dict, done_handle: str | None) -> str | None:
    if reason := scan_sessions.removal_blocker(row):
        return reason
    if keep_note(row.get("comment")):
        return "Orca のコメントで保持が指定されている"
    verdict = row.get("verdict") or {}
    state = verdict.get("class") or row["class"]
    if (state in ("blocked", "waiting", "in_progress", "working") or verdict.get("needs_user")
            or row.get("prompt_waiting") or row.get("marker_question") or row.get("codex_updates")
            or row.get("queued_input") or row.get("lost_schedules") or row.get("stop")
            or row.get("screen_progress") or row.get("unread_mail") or row.get("processes")
            or row.get("claude_sessions") and any(s.get("waitingFor") for s in row["claude_sessions"])
            or (row.get("claude") or {}).get("pending_questions")
            or any(not request.get("answered_in_chat_later") for session in row.get("codex") or []
                   for request in session.get("pending_requests") or [])
            or any(a.get("state") != "done" for a in row.get("agents") or [])):
        return "作業中・待機中・未解決の入力がある"
    if state not in ("finished", "unsure", "unstarted") and not done_handle:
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


def run_check(row: dict, *options: str) -> dict:
    path = row["path"]
    check = ["--worktree", path, *options]
    if environment := row.get("environment"):
        command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", check_host(environment), "zsh -l -s"]
        script = ('exec python3 "$HOME/.agents/skills/orca-session-triage/scripts/rm_check.py" '
                  + shlex.join(check) + "\n")
        output = subprocess.run(command, input=script, capture_output=True, text=True, timeout=240)
    else:
        output = subprocess.run([sys.executable, rm_check.__file__, *check],
                                capture_output=True, text=True, timeout=240)
    if output.returncode not in (0, 1):
        raise ValueError(f"rm_check で確認できない（{(output.stderr or output.stdout).strip()[:400]}）")
    start = output.stdout.find("{\n")
    result = json.loads(output.stdout[start:]) if start >= 0 else {}
    if result.get("worktree") != path:
        raise ValueError("rm_check の結果を作業場と照合できない")
    return result


def check_checkout(row: dict, pr: dict, handles: set[str], expected_repo: str | None) -> str:
    pr_head = pr["headRefOid"]
    pr_check = "--base" if pr["state"] == "CLOSED" else "--pr-head"
    result = run_check(row, "--since", row["scanned_at"], "--check-paused-holds", pr_check, pr_head)
    blockers = result.get("blockers")
    processes = result.get("processes")
    if not isinstance(blockers, list) or not isinstance(processes, list):
        raise ValueError("。".join(result.get("reasons") or ["rm_check の結果を確認できない"]))
    live_workers = [item for item in processes if item.get("in_orca_tab") and not item.get("idle_tab")]
    if handles and live_workers and all(item.get("tab") in handles for item in live_workers):
        blockers = [reason for reason in blockers if not reason.startswith(rm_check.TAB_PROCESS_BLOCKER)]
    if blockers or result.get("review") or result.get("containers") or result.get("automation_blocker"):
        raise ValueError("。".join(blockers or result.get("reasons") or ["確認が必要なファイルまたはコンテナがある"]))
    if result.get("ok") is not True and not live_workers:
        raise ValueError("rm_check が削除を許可していない")
    checkout = result.get("checkout") or {}
    if expected_repo and str(checkout.get("github") or "").casefold() != expected_repo.casefold():
        raise ValueError("完了報告の PR と Git の origin が一致しない")
    head = checkout.get("head") or ""
    if not scan_sessions.COMMIT_OID.fullmatch(head):
        raise ValueError("作業場の HEAD を確認できない")
    if checkout.get("unpushed") != 0 and head != pr_head:
        raise ValueError("未 push のコミットを確認できないか、未 push のコミットがある")
    return head


def cleanup(row: dict, args: argparse.Namespace, host: close_tabs.OrcaTabs) -> None:
    directory = args.state_file.expanduser().parent
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "pr-cleanup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cleanup_locked(row, args, host)


def cleanup_locked(row: dict, args: argparse.Namespace, host: close_tabs.OrcaTabs) -> None:
    name = scan_sessions.row_name(row)
    environment, path = row.get("environment"), row["path"]
    inbox, projects = Path(args.inbox).expanduser(), Path(args.claude_projects).expanduser()
    caller = close_tabs.Caller.from_environment()
    done_handle = getattr(args, "done_handle", None)
    preview = getattr(args, "cleanup_preview", False)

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
        return result

    try:
        reported = scan_sessions.PR_URL.fullmatch(getattr(args, "done_pr", None) or "") if done_handle else None
        from_report = not completed_pr(row) and reported is not None
        if not completed_pr(row) and not from_report:
            raise ValueError("終了した PR を確認できない")
        if reason := pending(row, done_handle):
            raise ValueError(reason)
        if not row.get("orca_identity"):
            raise ValueError("走査に Orca の作業場識別子がない")
        selector = f"identity:{row['orca_identity']}"
        live_workspace = workspace()
        scanned_pr = row.get("pr") or {}
        repo = scanned_pr.get("repository") or scan_sessions.github_of(row)
        if from_report:
            if repo and reported[1].casefold() != repo.casefold():
                raise ValueError("完了報告の PR と作業場のリポジトリが一致しない")
            repo = reported[1]
            number = reported[2]
        else:
            number = str(scanned_pr["number"])
        if not scan_sessions.SLUG.fullmatch(repo):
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
            if pr["state"] == "CLOSED" and merged_pr_head.gh_json(*gh_args) != pr:
                raise ValueError("GitHub で PR の状態または head が変わった")

        live = host.terminals(environment, path)
        handles = {handle for tab in live if isinstance(handle := tab.get("handle"), str) and handle}
        fresh = check_pending()
        cards = {card.get("handle") for card in fresh.get("done_cards") or []}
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
        head = check_checkout(row, pr, handles, expected_repo) if handles or preview else None
        for dry_run in (True,) if preview else (True, False):
            for handle in sorted(handles):
                check_pending()
                if not dry_run:
                    check_closed_pr()
                ok, message = close_tabs.close_one([tab_row], handle, host, projects, inbox, caller,
                                                   args.state_file.expanduser(), unattended=True, preview=dry_run)
                if not ok:
                    raise ValueError(message.partition(" -> ")[2] or message)
                if not dry_run:
                    print(f"{name}: {message}", flush=True)
        if preview:
            print(f"{name}: WORKTREE READY", flush=True)
            return
        if host.terminals(environment, path):
            raise ValueError("端末が残っている")
        checked = check_checkout(row, pr, set(), expected_repo)
        if head is not None and checked != head:
            raise ValueError("走査後に HEAD が変わった")
        check_pending()
        check_closed_pr()
        if workspace().get("head") != checked or host.terminals(environment, path):
            raise ValueError("HEAD が変わったか端末が残っている")
        host.run(environment, "worktree", "rm", "--worktree", selector)
        where = () if environment else ("--orca", host.orca)
        result = run_check(row, "--confirm-gone", *where)
        if result.get("gone") is not True or result.get("in_orca") is not False or result.get("on_disk") is not False:
            raise ValueError(f"削除を確認できない（Orca={result.get('in_orca')}, ディスク={result.get('on_disk')}）")
        print(f"{name}: WORKTREE REMOVED (in_orca=false, on_disk=false)", flush=True)
    except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError, RuntimeError, KeyError, TypeError) as error:
        detail = getattr(error, "stderr", None) or str(error)
        print(f"{name}: WORKTREE KEPT -> {' '.join(str(detail).split())[:600]}", flush=True)
