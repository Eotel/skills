#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Show macOS notifications for new asks and check completed PR reports for cleanup.

Pressing the notification brings the sender's agent tab forward when
terminal-notifier is installed and the agent host can still find that tab;
otherwise the notification only shows the ask. This reader has its own byte
cursor. The launchd service initializes that cursor at the current end, so
enabling alerts never replays old questions.
"""

import argparse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from itertools import takewhile
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import time
from threading import Thread
from typing import Any, Protocol
from uuid import UUID

import hourly_runtime
from inbox_read import complete_end


APPLE_SCRIPT = (
    "on run argv",
    "display notification (item 2 of argv) with title (item 1 of argv)",
    "end run",
)

Item = Mapping[str, object]


@dataclass(frozen=True)
class Command:
    """Run this argv when the notification is pressed."""

    argv: tuple[str, ...]


@dataclass(frozen=True)
class Link:
    """Open this URL when the notification is pressed."""

    url: str


ClickAction = Command | Link


class SenderTabs(Protocol):
    """The agent host that knows where the lane behind an ask is running."""

    def action(self, item: Item) -> ClickAction | None: ...


class Notifier(Protocol):
    def show(self, title: str, body: str, action: ClickAction | None) -> None: ...


def same_machine(left: str, right: str) -> bool:
    return left.removesuffix(".local").casefold() == right.removesuffix(".local").casefold()


@dataclass(frozen=True)
class OrcaTabs:
    """Find the sender's tab with the Orca CLI; another Mac is a paired Orca environment."""

    orca: str
    local_host: str
    # Paired server per host. A server sometimes stalls a call; asking once keeps the next asks prompt.
    paired: dict[str, str] = field(default_factory=dict)

    def result(self, *args: str) -> dict[str, Any]:
        # Calls answer in under 3 seconds; a stalled server would delay every later notification.
        out = subprocess.run([self.orca, *args, "--json"], capture_output=True, text=True,
                             check=True, timeout=5).stdout
        data = json.loads(out)
        return data.get("result", data)

    def environment(self, host: str) -> str | None:
        """Name of the paired Orca server on host; None for this Mac."""
        if not host or same_machine(host, self.local_host):
            return None
        machine = host.removesuffix(".local").casefold()
        if machine not in self.paired:
            names = (environment["name"] for environment in self.result("environment", "list")["environments"])
            for name in names:
                try:
                    reported = self.result("host", "name", "--environment", name)["machineName"]
                except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                    continue
                if same_machine(reported, host):
                    self.paired[machine] = name
                    break
            else:
                raise LookupError(f"no reachable paired Orca server runs on {host}")
        return self.paired[machine]

    def action(self, item: Item) -> ClickAction | None:
        errors = (OSError, ValueError, KeyError, LookupError, subprocess.SubprocessError)
        handle = item.get("handle")
        try:
            environment = self.environment(str(item.get("host") or ""))
        except errors as exc:
            print(f"inbox-alert: cannot find the sender's Orca: {exc}", file=sys.stderr)
            return None
        target = ("--environment", environment) if environment else ()
        try:
            terminals = [terminal for terminal in hourly_runtime.terminal_list(self.orca, *target, timeout=5)
                         if terminal.get("connected")]
        except errors as exc:
            # The reported tab is usually still open, so pressing it can switch there.
            print(f"inbox-alert: cannot check the sender's tab: {exc}", file=sys.stderr)
            return Command((self.orca, "terminal", "switch", "--terminal", str(handle), *target)) if handle else None
        if not any(terminal.get("handle") == handle for terminal in terminals):
            # The sender's tab closed; its lane may have started a new agent in the same worktree.
            lane = [terminal["handle"] for terminal in terminals if terminal.get("agentIdentity")
                    and item.get("worktree") == Path(str(terminal.get("worktreePath") or "/")).name]
            if len(lane) != 1:
                return None
            handle = lane[0]
        # When Orca ships an orca:// link to a tab, return a Link built here instead.
        return Command((self.orca, "terminal", "switch", "--terminal", str(handle), *target))


@dataclass(frozen=True)
class AppleScript:
    """Plain notification; AppleScript cannot attach a click action."""

    def show(self, title: str, body: str, action: ClickAction | None) -> None:
        command = ["/usr/bin/osascript"]
        for line in APPLE_SCRIPT:
            command.extend(("-e", line))
        subprocess.run([*command, title, body], check=True, timeout=15,
                       capture_output=True, text=True)


@dataclass(frozen=True)
class TerminalNotifier:
    path: str

    def show(self, title: str, body: str, action: ClickAction | None) -> None:
        match action:
            case Command(argv):
                click: tuple[str, ...] = ("-execute", shlex.join(argv))
            case Link(url):
                click = ("-open", url)
            case None:
                click = ()
        subprocess.run([self.path, "-title", title, "-message", body, *click], check=True,
                       timeout=15, capture_output=True, text=True)


def notify(item: Item, tabs: SenderTabs, notifier: Notifier) -> None:
    lane = str(item.get("worktree") or item.get("handle") or "担当未記載").splitlines()[0]
    first_line = str(item.get("text") or "確認依頼が届きました").splitlines()[0]
    title, body = f"担当からの確認依頼: {lane[:80]}", first_line[:180]
    try:
        notifier.show(title, body, tabs.action(item))
    except subprocess.CalledProcessError as exc:
        # terminal-notifier exits non-zero until notifications are allowed for it.
        print(f"inbox-alert: {exc}: {exc.stderr or ''}".rstrip(), file=sys.stderr)
        AppleScript().show(title, body, None)
    print(f"ask alert: {lane}", flush=True)


def process(inbox: Path, cursor: Path, send: Callable[[dict[str, object]], None],
            done: Callable[[dict[str, object]], None] | None = None) -> int:
    start = int(cursor.read_text().strip())
    with inbox.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        if start > size:
            start = 0
        stream.seek(start)
        data = stream.read()
    end = complete_end(data)
    position = start
    for raw in data[:end].splitlines(keepends=True):
        try:
            item = json.loads(raw)
        except ValueError:
            item = None
        if isinstance(item, dict):
            if item.get("kind") == "ask":
                send(item)
            elif item.get("kind") == "done" and done:
                done(item)
        position += len(raw)
        temporary = cursor.with_name(cursor.name + ".tmp")
        temporary.write_text(str(position))
        temporary.replace(cursor)
    return position


def queue_cleanup(directory: Path, item: dict[str, object]) -> None:
    import scan_sessions

    try:
        report_id = UUID(str(item["id"]))
    except (ValueError, KeyError):
        return
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    scan_sessions.write_json_atomically(directory / f"{report_id}.json", item)


def cleanup_reports(directory: Path, tabs: OrcaTabs, inbox: Path) -> None:
    import pr_cleanup

    retry: dict[Path, float] = {}
    while True:
        for path in sorted(directory.glob("*.json")):
            if time.monotonic() < retry.get(path, 0):
                continue
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(item, dict):
                    raise ValueError("done report must be an object")
                receipt = path.with_suffix(".receipt")
                if cleanup_report(item, tabs, inbox, pr_cleanup.IDLE.total_seconds() + 60, receipt):
                    path.unlink(missing_ok=True)
                    receipt.unlink(missing_ok=True)
                    retry.pop(path, None)
                elif receipt.exists():
                    retry[path] = time.monotonic() + 60
            except (OSError, ValueError, LookupError, subprocess.SubprocessError) as error:
                print(f"done cleanup: {path.stem}: {error}", file=sys.stderr, flush=True)
                retry[path] = time.monotonic() + 60
        time.sleep(2)


def cleanup_report(item: Mapping[str, object], tabs: OrcaTabs, inbox: Path, delay: float, receipt: Path) -> bool:
    import pr_cleanup
    import scan_sessions

    repo, lane, handle, machine = (item.get(key) for key in ("repo", "worktree", "handle", "host"))
    timestamp = item.get("ts")
    reported = scan_sessions.parse_time(timestamp) if isinstance(timestamp, str) else None
    if (not all(isinstance(value, str) and value for value in (repo, lane, handle, machine)) or reported is None
            or item.get("follow_up_due") or item.get("follow_up_after") or item.get("waits_on")):
        return True
    age = (datetime.now(timezone.utc) - reported).total_seconds()
    if receipt.exists() and pr_cleanup.confirm_removal(json.loads(receipt.read_text()), tabs.orca):
        return True
    if age < delay:
        return False
    if age >= 1800:
        print(f"done cleanup: {repo}/{lane}: 確認期限を過ぎました", file=sys.stderr, flush=True)
        return True
    if receipt.exists():
        return False
    environment = tabs.environment(str(machine))
    name = f"{environment}::{repo}/{lane}" if environment else f"{repo}/{lane}"
    pr = pr_cleanup.reported_pr(item.get("text"), item.get("repo_slug"))
    scan = Path(__file__).with_name("scan_sessions.py")
    subprocess.run([sys.executable, str(scan), "--orca", tabs.orca, "--inbox", str(inbox),
                    "--cleanup-pr", "--only", name, "--done-handle", str(handle), "--done-cleanup-receipt", str(receipt),
                    *(["--done-pr", pr] if pr else [])],
                   stdin=subprocess.DEVNULL, check=True, timeout=600)
    return True


def ask_lead(workspace: Path, text: str) -> None:
    notify = Path.home() / ".local/share/eotel-harness/current/bin/triage-notify"
    subprocess.run([str(notify), "--kind", "ask", "--waits-on", "指揮", text], cwd=workspace, check=True, timeout=30)


def check_blocking_tab(records: list[dict], marker: Path, workspace: Path) -> None:
    """Ask the lead once when the same tab made the precheck skip the latest three runs."""
    tabs = [hourly_runtime.working_tabs(run) for run in records]
    if len(tabs) < 3 or not (repeated := set.intersection(*map(set, tabs[:3]))):
        return
    skips = [str(run["id"]) for run, _ in takewhile(lambda pair: repeated & pair[1].keys(), zip(records, tabs))]
    if marker.exists() and marker.read_text().strip() in skips:
        return
    blocking = "\n".join(f"- {tab['handle']}「{tab['name']}」最後の更新 {hourly_runtime.local_minute(tab['updated'])}"
                         for pane, tab in tabs[0].items() if pane in repeated)
    ask_lead(workspace, f"同じタブが作業中のため、定時処理を{len(skips)}回連続で開始できませんでした。\n{blocking}\n"
                        "タブの状態を確認し、作業が終わっている場合は閉じてください。")
    marker.write_text(skips[0])


def check_prechecks(records: list[dict], marker: Path, workspace: Path) -> None:
    failures = []
    for run in records:
        reason = hourly_runtime.precheck_reason(run)
        if not reason or hourly_runtime.TURN_WORKING.fullmatch(reason):
            break
        failures.append(str(run["id"]))
    if len(failures) < 2 or marker.exists() and marker.read_text().strip() in failures:
        return
    detail = hourly_runtime.precheck_reason(records[0])
    ask_lead(workspace, f"定時処理の事前検査が{len(failures)}回連続で異常終了しました。"
                        f"直近の理由は「{detail}」です。hourly_runs.py で登録内容を確認し、復旧をお願いします。")
    marker.write_text(failures[0])


def watch_prechecks(orca: str, directory: Path) -> None:
    while True:
        try:
            for automation in hourly_runtime.hourly_automations(orca):
                workspace = hourly_runtime.workspace_path(automation.get("workspaceId"))
                if not workspace or not automation.get("enabled", True):
                    continue
                scheduled = hourly_runtime.automation_runs(orca, automation)
                scheduled.sort(key=lambda run: run.get("scheduledFor") or 0, reverse=True)
                check_prechecks(scheduled, directory / f"precheck-{automation['id']}.alert", Path(workspace))
                check_blocking_tab(scheduled, directory / f"blocking-tab-{automation['id']}.alert", Path(workspace))
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            print(f"precheck alert: {error}", file=sys.stderr)
        time.sleep(300)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inbox", type=Path, default=Path.home() / ".cache/orca-briefs/triage-inbox.jsonl")
    parser.add_argument("--cursor", type=Path, default=Path.home() / ".cache/orca-session-triage/inbox-alert.offset")
    parser.add_argument("--once", action="store_true", help="read available records once, then exit")
    args = parser.parse_args(argv)
    tabs = OrcaTabs(shutil.which("orca") or "orca", socket.gethostname())
    done = None
    if not args.once and args.inbox == parser.get_default("inbox") and args.cursor == parser.get_default("cursor"):
        Thread(target=watch_prechecks, args=(tabs.orca, args.cursor.parent), daemon=True).start()
        directory = args.cursor.parent / "done-cleanup"
        Thread(target=cleanup_reports, args=(directory, OrcaTabs(tabs.orca, tabs.local_host), args.inbox),
               daemon=True).start()
        done = partial(queue_cleanup, directory)
    path = shutil.which("terminal-notifier")
    notifier: Notifier = TerminalNotifier(path) if path else AppleScript()
    try:
        while True:
            process(args.inbox, args.cursor, partial(notify, tabs=tabs, notifier=notifier), done)
            if args.once:
                return 0
            time.sleep(2)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"inbox-alert: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
