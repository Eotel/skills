#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Poll a re-read list of owner/repo#N PRs and persist event history as JSON.

Events: merged or closed, CI result per head, conflicts, new reviews and comments,
and each Codex review's status, which Codex edits into one summary comment. When
Codex has no code review for the current head --codex-wait minutes after the
watcher first saw that head, CODEX NONE is printed once for that head, only in a
repository where Codex has commented before (one search API call per repository per
run, made when the line would be printed; a failed search prints nothing and is
retried on the next poll, not for the other PRs of that repository in the same poll). A CI
FAILURE line ends with 未起動 ["job", ...]: <reason> for the failed GitHub Actions
jobs whose first annotation says GitHub never started them (an Actions budget or the
spending limit), read once per failed result with one REST call per failed job.
When available, the same line shows the organization's Actions budget, spending
stop setting, and monthly net amount from the billing budgets and usage APIs.

Cost per cycle: one `gh api rate_limit`, which does not count against the primary
rate limits (it can count against secondary limits), then one GraphQL `gh pr view`
per open PR. The three REST feeds (reviews, line comments, issue comments; one call
per 100 items each) are read only after the PR's updatedAt moves, which GitHub does
for new comments, reviews, pushes and comment edits, and once more on the next cycle
because updatedAt counts whole seconds. A PR whose merge or close is recorded in the
state file is not read again; to watch it after a reopen, stop the watcher, remove
the PR's entry from the state file, and start the watcher again (a running watcher
keeps the entry in memory and writes it back). While fewer than 1000 GraphQL points
remain, the cycle prints RATE_LIMIT_LOW and sleeps until the reset.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
from functools import cache, partial
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


MIN_INTERVAL = 60
MIN_GRAPHQL_REMAINING = 1000
CODEX_WAIT_MINUTES = 5.0
CODEX_LOGIN = "chatgpt-codex-connector[bot]"
TERMINAL = ("MERGED", "CLOSED")
SUCCESS = {"SUCCESS", "NEUTRAL", "SKIPPED"}
FAILURE = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}
# GitHub's annotation on a job it never ran, e.g. "... because an Actions budget is preventing further use."
NOT_STARTED = "The job was not started because"
ACTIONS_JOB = re.compile(r"/actions/runs/\d+/job/(\d+)")
# Codex edits one summary comment in place, so its review progress never arrives as a new comment.
CODEX_MARKER = re.compile(r"<!--\s*(codex-review-state|codex-security-review):v1\s*(\{.*?\})\s*-->", re.S)
# The visible table row, e.g. "| 📝 **Code Review** | ✅ **Completed** ... | `38e31d6` |".
CODEX_ROW = re.compile(r"\*\*(Code|Security) Review\*\*\s*\|[^|]*?\*\*(\w+)\*\*[^|]*\|\s*`([0-9a-f]{7,40})`")


def finished_checks(checks: list[dict]) -> tuple[bool, list[str]]:
    """Classify a gh statusCheckRollup, including check runs and legacy statuses."""
    failed = []
    for check in checks:
        if "status" in check:
            if (check.get("status") or "").upper() != "COMPLETED":
                return False, []
            result = (check.get("conclusion") or "").upper()
        else:
            result = (check.get("state") or "").upper()
        if result not in SUCCESS | FAILURE:
            return False, []
        if result in FAILURE:
            failed.append(check.get("name") or check.get("context") or "?")
    return bool(checks), failed


def not_started_note(reasons: dict[str, str], billing: Callable[[], str] = str) -> str:
    """' 未起動 ["job", ...]: <reason>' per reason the named jobs share; empty without one."""
    jobs: dict[str, list[str]] = {}
    for name, reason in reasons.items():
        jobs.setdefault(reason, []).append(name)
    return ("".join(f" 未起動 {json.dumps(names, ensure_ascii=False)}: {reason}" for reason, names in jobs.items())
            + billing()) if jobs else ""


def actions_billing_note(owner: str) -> str:
    def get(suffix: str) -> dict:
        try:
            data = gh_json(["api", f"organizations/{owner}/settings/billing/{suffix}"])
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return {}
        return data if isinstance(data, dict) else {}

    def items(data: dict, field: str) -> list[dict] | None:
        values = data.get(field)
        return values if isinstance(values, list) and all(isinstance(item, dict) for item in values) else None

    now = datetime.now(timezone.utc)
    budgets = []
    page = 1
    while True:
        data = get(f"budgets?per_page=100&page={page}")
        batch = items(data, "budgets")
        if not batch:
            break
        budgets.extend(batch)
        if data.get("has_next_page") is not True:
            break
        page += 1
    amounts = []
    for budget in budgets:
        products = budget.get("budget_product_skus")
        if not isinstance(products, list):
            products = [budget.get("budget_product_sku")]
        if budget.get("budget_scope") != "organization" or "actions" not in products:
            continue
        amount, stopped = budget.get("budget_amount"), budget.get("prevent_further_usage")
        if type(amount) in (int, float):
            setting = {True: "（上限で停止）", False: "（上限で停止しない）"}[stopped] if isinstance(stopped, bool) else ""
            amounts.append(f"予算 ${amount:,.2f}{setting}")
    usage = items(get(f"usage?year={now.year}&month={now.month}"), "usageItems")
    if usage is not None:
        total = 0.0
        for item in usage:
            if str(item.get("product") or "").casefold() != "actions":
                continue
            net = item.get("netAmount")
            if not isinstance(net, (int, float)) or isinstance(net, bool):
                break
            total += net
        else:
            amounts.append(f"当月の純利用額 ${total:,.2f}")
    return " | Actions " + "・".join(dict.fromkeys(amounts)) if amounts else ""


def unstarted_jobs(repo: str, checks: list[dict]) -> dict[str, str]:
    """{name: reason} of the failed GitHub Actions jobs whose first annotation says GitHub never started them.

    The job id in a check's detailsUrl is its check-run id. A read that fails leaves that job out.
    """
    reasons = {}
    for check in checks:
        job = ACTIONS_JOB.search(check.get("detailsUrl") or "")
        if not job or (check.get("conclusion") or "").upper() not in FAILURE:
            continue
        try:
            annotations = gh_json(["api", f"repos/{repo}/check-runs/{job[1]}/annotations?per_page=1"])
        except (ValueError, subprocess.TimeoutExpired):
            continue
        message = str((annotations[0] or {}).get("message") or "") if isinstance(annotations, list) and annotations else ""
        if message.startswith(NOT_STARTED):
            reasons[check.get("name") or "?"] = message
    return reasons


def codex_reviews(comments: list[dict]) -> dict[str, tuple[str, str, bool | None]]:
    """Map each Codex review kind to (commit sha, status, has_any_findings) from its summary comment."""
    reviews = {}
    for item in comments:
        if not (item.get("user") or {}).get("login", "").startswith("chatgpt-codex-connector"):
            continue
        for marker, raw in CODEX_MARKER.findall(item.get("body") or ""):
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            if marker == "codex-review-state":
                for kind in ("code_review", "security_review"):
                    review = data.get(kind) or {}
                    if review.get("status"):
                        reviews[kind] = (review.get("commit_sha") or "", review["status"], review.get("has_any_findings"))
            elif data.get("status"):
                # This marker carries only the security review.
                reviews.setdefault("security_review", (data.get("headSha") or "", data["status"], None))
        # Without the state marker, the code review shows only in the table.
        for review, status, sha in CODEX_ROW.findall(item.get("body") or ""):
            reviews.setdefault(f"{review.lower()}_review", (sha, status.lower(), None))
    return reviews


def diff_events(spec: str, previous: dict, snapshot: dict, me: str,
                unstarted: Callable[[list[dict]], dict[str, str]] = lambda checks: {},
                now: float | None = None, codex_wait: float = CODEX_WAIT_MINUTES * 60,
                codex_used: Callable[[], bool] = lambda: True,
                billing: Callable[[], str] = str) -> tuple[list[str], dict]:
    """Diff: return (event lines, new state) without mutating either input.

    `unstarted(checks)` names the failed jobs GitHub never started, with the reason (see unstarted_jobs); it is
    called only for a new CI FAILURE. `now` (epoch seconds, default the current time) and `codex_wait`
    (seconds) decide when an open head without a Codex code review is reported; `codex_used()`, called only
    then, says whether Codex reviews PRs in the repository at all.

    snapshot contains the gh PR view fields plus reviews, line_comments and
    comments arrays, which are absent when they were not read. Absent feeds report
    nothing, because only unseen IDs and changed Codex reviews are reported.
    previous is the returned state from the last successful poll (or an empty
    dict). CI history and feed IDs survive pending checks and retries.
    """
    state = dict(previous or {})
    events = []
    if "comments" in snapshot:
        updated_at = snapshot.get("updatedAt")
        # Two reads at one updatedAt rule out a change later in that same second.
        if updated_at and updated_at == state.get("feeds_read_at"):
            state["feeds_settled_at"] = updated_at
        state["feeds_read_at"] = updated_at
    current_state = snapshot["state"]
    if current_state in TERMINAL and current_state != state.get("state"):
        events.append(f"{spec} {current_state}")
    state["state"] = current_state
    checks = snapshot.get("statusCheckRollup") or []
    done, failed = finished_checks(checks)
    if current_state == "OPEN" and done:
        head = snapshot["headRefOid"]
        result = "FAILURE" if failed else "SUCCESS"
        terminal_results = sorted(
            ("check", check.get("name") or "?", (check.get("conclusion") or "").upper())
            if "status" in check else
            ("status", check.get("context") or "?", (check.get("state") or "").upper())
            for check in checks
        )
        signature = json.dumps([head, result, terminal_results], ensure_ascii=False, separators=(",", ":"))
        if state.get("ci") != signature:
            detail = (" failed=" + json.dumps(failed, ensure_ascii=False) + not_started_note(unstarted(checks), billing)
                      if failed else "")
            events.append(f"{spec} CI {result} ({len(checks)} checks, {len(failed)} failed, head {head[:9]}){detail}")
        state["ci"] = signature
    mergeable = snapshot.get("mergeable") or ""
    if current_state == "OPEN" and mergeable == "CONFLICTING" and state.get("mergeable") != "CONFLICTING":
        events.append(f"{spec} CONFLICTING with base")
    state["mergeable"] = mergeable
    seen = set(state.get("seen") or [])
    for feed, kind, extra_field in (
        ("reviews", "REVIEW", "state"),
        ("line_comments", "LINE", "path"),
        ("comments", "COMMENT", None),
    ):
        for item in snapshot.get(feed) or []:
            # Draft reviews are private until submitted.
            if feed == "reviews" and item.get("state") == "PENDING":
                continue
            identity = f"{kind}:{item['id']}"
            if identity in seen:
                continue
            seen.add(identity)
            who = (item.get("user") or {}).get("login", "?")
            if who.casefold() == me.casefold():
                continue
            extra = item.get(extra_field, "") if extra_field else ""
            body = " ".join((item.get("body") or "").split())[:120]
            events.append(f"{spec} NEW {kind} by {who} {extra} :: {body}")
    state["seen"] = sorted(seen)
    codex = dict(state.get("codex") or {})
    for kind, (sha, status, findings) in sorted(codex_reviews(snapshot.get("comments") or []).items()):
        signature = [sha, status, findings]
        if codex.get(kind) != signature:
            note = {True: ", findings", False: ", no findings"}.get(findings, "")
            events.append(f"{spec} CODEX {kind} {status.upper()} (head {sha[:9]}{note})")
        codex[kind] = signature
    state["codex"] = codex
    head = snapshot.get("headRefOid") or ""
    now = time.time() if now is None else now
    if head != state.get("head"):
        state["head"], state["head_seen_at"] = head, now
    reviewed = (codex.get("code_review") or [""])[0]
    if (current_state == "OPEN" and head and state.get("codex_none") != head
            and not (len(reviewed) >= 7 and head.startswith(reviewed))
            and now - state["head_seen_at"] >= codex_wait and codex_used()):
        events.append(f"{spec} CODEX NONE on head {head[:7]} after {codex_wait / 60:g} min")
        state["codex_none"] = head
    return events, state


def codex_commented(repo: str, cache: dict[str, bool], failed: set[str]) -> bool:
    """Whether Codex has commented on any issue or PR in `repo`, searched once per repository and kept in `cache`.

    A failed search answers False and goes into `failed`, which the caller empties every poll: the other PRs of
    that repository skip the search in the same poll, and the next poll asks again.
    """
    if repo in failed:
        return False
    if repo not in cache:
        try:
            found = gh_json(["api", "-X", "GET", "search/issues", "-f", f"q=repo:{repo} commenter:{CODEX_LOGIN}",
                             "-f", "per_page=1"])
            if not isinstance(found, dict):
                raise ValueError("gh search response must contain a JSON object")
            cache[repo] = int(found["total_count"]) > 0
        except (ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
            print(f"watch_prs: Codex history check for {repo} failed: {exc}", file=sys.stderr, flush=True)
            failed.add(repo)
            return False
    return cache[repo]


def gh_json(args: list[str]) -> dict | list:
    result = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise ValueError("gh failed: " + result.stderr.strip())
    value = json.loads(result.stdout)
    if not isinstance(value, (dict, list)):
        raise ValueError("gh response must contain a JSON object or array")
    return value


def graphql_budget() -> tuple[int, int]:
    """Return the GraphQL points remaining and their reset epoch; this read is free."""
    budget = gh_json(["api", "rate_limit"])
    if not isinstance(budget, dict):
        raise ValueError("gh rate limit response must contain a JSON object")
    graphql = budget["resources"]["graphql"]
    return int(graphql["remaining"]), int(graphql["reset"])


def fetch_snapshot(spec: str, previous: dict) -> dict:
    repo, number = spec.split("#", 1)
    view = gh_json(["pr", "view", number, "--repo", repo, "--json", "state,headRefOid,mergeable,statusCheckRollup,updatedAt"])
    if not isinstance(view, dict):
        raise ValueError("gh PR response must contain a JSON object")
    if view.get("updatedAt") and view["updatedAt"] == previous.get("feeds_settled_at"):
        return view
    for feed, endpoint in (
        ("reviews", f"repos/{repo}/pulls/{number}/reviews"),
        ("line_comments", f"repos/{repo}/pulls/{number}/comments"),
        ("comments", f"repos/{repo}/issues/{number}/comments"),
    ):
        pages = gh_json(["api", "--paginate", "--slurp", endpoint + "?per_page=100"])
        if not isinstance(pages, list):
            raise ValueError("gh paginated response must contain a JSON array")
        view[feed] = [item for page in pages for item in page]
    # A failure in any feed leaves the prior state intact for the next poll.
    return view


def load_state(path: Path) -> dict[str, dict]:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict) or any(not isinstance(value, dict) for value in state.values()):
        raise ValueError("state file must contain a JSON object of PR states")
    return state


@contextmanager
def sole_watcher(state_file: Path) -> Generator[None]:
    """Hold the state file's lock for this run: two watchers would each mark events as seen for the other."""
    with state_file.with_name(state_file.name + ".lock").open("a+", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.seek(0)
            pid, _, started = lock.read().strip().partition(" ")
            raise ValueError(
                f"{state_file} is in use by another watcher (PID {pid or 'unknown'}, started {started or 'unknown'}); "
                f"stop it with `kill {pid or '<PID>'}` or give this one its own --state-file") from None
        lock.truncate(0)
        lock.write(f"{os.getpid()} {datetime.now().astimezone().isoformat(timespec='seconds')}\n")
        lock.flush()
        yield


def read_specs(path: Path) -> list[str]:
    specs = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*", line):
            raise ValueError(f"invalid PR spec on list line {number}; expected owner/repo#N")
        if line not in specs:
            specs.append(line)
    return specs


def poll_interval(value: str) -> float:
    interval = float(value)
    if not MIN_INTERVAL <= interval < float("inf"):
        raise argparse.ArgumentTypeError(f"interval must be at least {MIN_INTERVAL} seconds and finite")
    return interval


def codex_wait_minutes(value: str) -> float:
    minutes = float(value)
    if not 0 < minutes < float("inf"):
        raise argparse.ArgumentTypeError("codex wait must be a positive, finite number of minutes")
    return minutes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("list_file", type=Path, help="one owner/repo#N per line; blank lines and # comments are ignored")
    parser.add_argument("--state-file", type=Path, required=True, help="persisted event state; a missing file starts empty")
    parser.add_argument("--me", required=True, help="ignore reviews and comments by this GitHub login")
    parser.add_argument("--baseline", action="store_true", help="silently record new PRs during the first cycle")
    parser.add_argument(
        "--interval", type=poll_interval, default=MIN_INTERVAL,
        help=f"poll interval in seconds, at least {MIN_INTERVAL}; smaller values are rejected (default: {MIN_INTERVAL})",
    )
    parser.add_argument(
        "--codex-wait", type=codex_wait_minutes, default=CODEX_WAIT_MINUTES, metavar="MINUTES",
        help="print CODEX NONE once for a head that has no Codex code review this many minutes after the "
             "watcher first saw it, in a repository where Codex has commented before "
             f"(default: {CODEX_WAIT_MINUTES:g})",
    )
    parser.add_argument("--once", action="store_true", help="poll one cycle and exit; exits 1 instead of sleeping on RATE_LIMIT_LOW")
    args = parser.parse_args(argv)
    try:
        with sole_watcher(args.state_file):
            states = load_state(args.state_file)
            codex_repos: dict[str, bool] = {}
            first_cycle = True
            while True:
                had_errors = False
                codex_search_failed: set[str] = set()
                billing_for_owner = cache(actions_billing_note)
                try:
                    remaining, reset = graphql_budget()
                except FileNotFoundError:
                    raise ValueError("gh CLI is required") from None
                except (ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
                    # The budget check is advisory, so a failed check still polls.
                    print(f"watch_prs: rate limit check failed: {exc}", file=sys.stderr, flush=True)
                else:
                    if remaining < MIN_GRAPHQL_REMAINING:
                        reset_at = datetime.fromtimestamp(reset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                        print(f"RATE_LIMIT_LOW graphql remaining={remaining} reset={reset_at}", flush=True)
                        if args.once:
                            return 1
                        time.sleep(max(reset - time.time(), args.interval))
                        continue
                # Callers can add or remove PRs while this process is running.
                for spec in read_specs(args.list_file):
                    previous = states.get(spec, {})
                    if previous.get("state") in TERMINAL:
                        continue
                    try:
                        snapshot = fetch_snapshot(spec, previous)
                        repo = spec.split("#", 1)[0]
                        events, updated = diff_events(spec, previous, snapshot, args.me, partial(unstarted_jobs, repo),
                                                      codex_wait=args.codex_wait * 60,
                                                      codex_used=partial(codex_commented, repo, codex_repos,
                                                                         codex_search_failed),
                                                      billing=partial(billing_for_owner, repo.partition("/")[0]))
                    except FileNotFoundError:
                        raise ValueError("gh CLI is required") from None
                    except (ValueError, KeyError, subprocess.TimeoutExpired) as exc:
                        had_errors = True
                        print(f"{spec} watcher error: {exc}", file=sys.stderr, flush=True)
                        continue
                    silent = args.baseline and first_cycle and spec not in states
                    states[spec] = updated
                    if not silent:
                        for event in events:
                            print(event, flush=True)
                # Atomic replacement prevents an interrupted write from losing history.
                temporary = args.state_file.with_name(args.state_file.name + ".tmp")
                temporary.write_text(json.dumps(states, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                temporary.replace(args.state_file)
                if args.once:
                    return 1 if had_errors else 0
                first_cycle = False
                time.sleep(args.interval)
    except (OSError, ValueError) as exc:
        print(f"watch_prs: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
