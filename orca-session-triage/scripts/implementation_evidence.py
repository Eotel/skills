"""Find what was merged or reported on devel for a customer request after the request arrived.

A merge into the default branch is not a deployment: some repositories deploy to devel by hand. The
result only says that the run must judge the devel state now, from the merged pull requests and from
the lanes' own reports that name the request or its GitHub items.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from datetime import datetime
import json
import re
import subprocess
from typing import Any

import scan_sessions

GITHUB_REF = re.compile(
    r"github\.com/([\w.-]+/[\w.-]+)/(?:issues|pull)/(\d+)|(?<![\w./-])([A-Za-z][\w.-]*/[\w.-]+)#(\d+)",
    re.ASCII,
)
DEVEL_LANDED = re.compile(
    r"(?:devel|開発環境)[^\n。]{0,40}反映"
    r"(?:(?:(?:いた|致)?しました|されました)(?!ら)|した(?!後|あと|ら|い|場合)|済|(?:が|を|は)?完了(?!後|予定|待ち|次第|した[後ら]|しましたら|して(?:い|おり)?(?:ない|ません)))"
)
BACKLOG_KEY = re.compile(r"(?<![A-Z0-9_])[A-Z][A-Z0-9_]*-\d+(?![\d-])")
NOTHING_LANDED = re.compile(r"反映済みで、?未(?:返信|回答)の[^\n。]*(?:課題|依頼)[はがも]?(?:無|な[いくし]|ありません)")
HEADING = re.compile(r"(#{1,6})\s")
NOT_LANDED = re.compile(r"未反映|反映待ち|(?:反映|完了)して(?:い|おり)?(?:ない|ません)")
TRIAGE_WORKTREES = frozenset(("triage-hourly", "triage-lead"))
WRITE_PERMISSIONS = frozenset(("ADMIN", "MAINTAIN", "WRITE"))
MAX_REFS = 10
MAX_REPORTS = 5
REPORT_LINE_LIMIT = 200
PULL_REQUEST = (
    "number title state mergedAt baseRefName "
    "repository{nameWithOwner viewerPermission defaultBranchRef{name}}"
)
QUERY_ITEM = (
    "... on Issue{state title timelineItems(last:50,itemTypes:[CROSS_REFERENCED_EVENT]){nodes{"
    "... on CrossReferencedEvent{willCloseTarget source{... on PullRequest{"
    + PULL_REQUEST
    + "}}}}}}"
    "... on PullRequest{" + PULL_REQUEST + "}"
)


def github_refs(text: str) -> list[str]:
    return list(
        dict.fromkeys(
            f"{match[1] or match[3]}#{match[2] or match[4]}"
            for match in GITHUB_REF.finditer(text)
        )
    )


def writable(repository: Mapping[str, Any]) -> bool:
    """A customer comment can name any public repository; only ours can prove our own work."""
    return repository.get("viewerPermission") in WRITE_PERMISSIONS


def states_landing(text: str) -> bool:
    return any(DEVEL_LANDED.search(NOTHING_LANDED.sub("", line)) and not NOT_LANDED.search(line)
               for line in text.splitlines())


def passages(text: str) -> list[str]:
    """The parts of a report that each keep one subject: every headed section under the headings it belongs to, and
    each paragraph outside one."""
    found: list[list[str]] = [[]]
    above: list[tuple[int, str]] = []
    for line in text.splitlines():
        if heading := HEADING.match(line):
            level = len(heading[1])
            above = [(depth, title) for depth, title in above if depth < level]
            found.append([title for _, title in above])
            above.append((level, line))
        elif not above and not line.strip():
            found.append([])
        found[-1].append(line)
    return [passage for lines in found if (passage := "\n".join(lines).strip())]


def other_section(passage: str) -> bool:
    """Whether a passage sits under a heading that names a request."""
    return any(names_requests(line) for line in passage.splitlines() if HEADING.match(line))


def names_requests(line: str) -> bool:
    return bool(BACKLOG_KEY.search(line) or GITHUB_REF.search(line))


def read_items(refs: list[str], timeout: float) -> dict[str, dict[str, Any] | None]:
    aliases = []
    for index, ref in enumerate(refs):
        repository, _, number = ref.partition("#")
        owner, _, name = repository.partition("/")
        aliases.append(
            f'i{index}:repository(owner:"{owner}",name:"{name}")'
            f"{{viewerPermission issueOrPullRequest(number:{number}){{{QUERY_ITEM}}}}}"
        )
    result = subprocess.run(
        ["gh", "api", "graphql", "-f", "query=query{" + " ".join(aliases) + "}"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    document = json.loads(result.stdout) if result.stdout.strip() else {}
    data = document.get("data")
    if not isinstance(data, dict) or any(
        error.get("type") != "NOT_FOUND" for error in document.get("errors") or []
    ):
        raise ValueError("GitHub の実装状況を取得できませんでした。")
    return {
        ref: repository["issueOrPullRequest"]
        for index, ref in enumerate(refs)
        if writable(repository := data.get(f"i{index}") or {})
    }


def merged_landing(
    pull_request: Mapping[str, Any], since: datetime
) -> dict[str, str] | None:
    merged_at = scan_sessions.parse_time(pull_request.get("mergedAt"))
    repository = pull_request.get("repository") or {}
    default_branch = (repository.get("defaultBranchRef") or {}).get("name")
    if (
        merged_at is None
        or not writable(repository)
        or merged_at <= since
        or pull_request.get("baseRefName") != default_branch
    ):
        return None
    return {
        "ref": f"{repository['nameWithOwner']}#{pull_request['number']}",
        "at": merged_at.isoformat(),
        "source": "pull_request",
        "text": str(pull_request.get("title") or ""),
    }


def pull_requests_of(ref: str, item: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    if "timelineItems" not in item:
        return [item]
    repository = ref.partition("#")[0].lower()
    return [
        source
        for event in item["timelineItems"]["nodes"]
        if (source := event.get("source"))
        and (
            event.get("willCloseTarget")
            or source["repository"]["nameWithOwner"].lower() == repository
        )
    ]


def reported_landings(
    names: Iterable[str], reports: Iterable[Mapping[str, Any]], since: datetime,
    dismissed: Collection[str] = (),
) -> list[dict[str, str]]:
    """The latest MAX_REPORTS landings the lanes reported, and besides them every dismissed one, so that dismissing a
    report changes neither the evidence nor the digest a recorded artifact is kept by."""
    patterns = []
    for name in names:
        repository, _, number = name.partition("#")
        patterns.append(rf"(?<![\w-]){re.escape(name)}(?!\d)")
        if number:
            patterns.append(
                rf"github\.com/{re.escape(repository)}/(?:issues|pull)/{number}(?!\d)"
            )
    named = re.compile("|".join(patterns), re.IGNORECASE)
    found = []
    for report in reports:
        text = str(report.get("text") or "")
        at = scan_sessions.parse_time(report.get("ts"))
        if (
            report.get("kind") not in ("done", "info")
            or report.get("worktree") in TRIAGE_WORKTREES
            or at is None
            or at <= since
            or not named.search(text)
        ):
            continue
        parts = passages(text)
        led = bool(named.search(parts[0]))
        line = next(
            (
                line.strip()
                for part in parts
                for line in part.splitlines()
                if states_landing(line)
                and (
                    named.search(line)
                    or (named.search(part) or led and not other_section(part)) and not names_requests(line)
                )
            ),
            None,
        )
        if line:
            found.append(
                {
                    "ref": str(report.get("worktree") or "-"),
                    "at": at.isoformat(),
                    "source": "report",
                    "id": str(report.get("id") or ""),
                    "text": line[:REPORT_LINE_LIMIT],
                }
            )
    kept = {row["id"] for row in [row for row in found if row["id"] not in dismissed][-MAX_REPORTS:]}
    return [row for row in found if row["id"] in kept or row["id"] in dismissed]


def collect(
    key: str,
    request: str,
    related: Iterable[str],
    since: datetime,
    reports: Iterable[Mapping[str, Any]],
    timeout: float,
    dismissed: Collection[str] = (),
) -> dict[str, list[dict[str, str]]]:
    refs = list(dict.fromkeys((*github_refs(request), *related)))[:MAX_REFS]
    items = read_items(refs, timeout) if refs else {}
    landings: dict[str, dict[str, str]] = {}
    for ref, item in items.items():
        for pull_request in pull_requests_of(ref, item) if item else []:
            if landing := merged_landing(pull_request, since):
                landings[landing["ref"]] = landing
    return {
        "items": [
            {"ref": ref, "state": str(item["state"]), "title": str(item["title"])}
            if item
            else {"ref": ref, "state": "取得不可", "title": ""}
            for ref, item in items.items()
        ],
        "landings": [
            *sorted(landings.values(), key=lambda row: (row["at"], row["ref"])),
            *reported_landings((key, *items), reports, since, dismissed),
        ],
    }
