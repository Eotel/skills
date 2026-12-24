#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""List open issues of the screen repositories that name a server issue or PR which is still open.

A screen repository is one named `*-ui` (or `*-ui2`); every other repository of the owner counts as a server.
The result is a JSON array of rows: key, issue, title, assignees, server, server_title.
An unreadable repository exits 1 without a result, so a missing row always means the wait is over.
"""

from __future__ import annotations

import argparse
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import batched
import json
from pathlib import Path
import re
import subprocess
import sys

from harness_github import use_harness_account
import json_output
from scan_sessions import named_repository

SCREEN = re.compile(r"-ui\d*$")
REFERENCE = re.compile(
    r"(?:github\.com/(?P<url>[\w.-]+/[\w.-]+)/(?:pull|issues)/(?P<url_number>\d+)"
    r"|(?<![\w./-])(?P<repo>[A-Za-z][\w.-]*(?:/[\w.-]+)?)(?: ?(?:PR|Issue|の)){0,2} ?#(?P<number>\d+))"
    r"(?P<chained>(?:[ ・、,/と]*#\d+)*)",
    re.IGNORECASE | re.ASCII,
)
GH_TIMEOUT = 60
QUERY_SIZE = 50


@dataclass(frozen=True, order=True)
class Item:
    repository: str
    number: int

    def __str__(self) -> str:
        return f"{self.repository}#{self.number}"


def gh(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gh", *arguments], capture_output=True, text=True, timeout=GH_TIMEOUT
    )


def gh_rows(target: str, *arguments: str) -> list[dict]:
    result = gh(*arguments)
    if result.returncode:
        raise ValueError(f"{target}: {result.stderr.strip()}")
    return json.loads(result.stdout)


def references(text: str, screen: str, known: Collection[str]) -> set[Item]:
    found = set()
    for match in REFERENCE.finditer(text):
        name = match["url"] or match["repo"]
        repository = (
            next((repo for repo in known if repo.lower() == name.lower()), None)
            if "/" in name
            else named_repository(name, screen, known)
        )
        if repository and not SCREEN.search(repository):
            numbers = [
                match["url_number"] or match["number"],
                *re.findall(r"\d+", match["chained"]),
            ]
            found.update(Item(repository, int(number)) for number in numbers)
    return found


def open_items(items: tuple[Item, ...]) -> dict[Item, dict]:
    fields = "... on Issue{state title url} ... on PullRequest{state title url}"
    aliases = []
    for index, item in enumerate(items):
        owner, _, name = item.repository.partition("/")
        aliases.append(
            f'i{index}:repository(owner:"{owner}",name:"{name}")'
            f"{{issueOrPullRequest(number:{item.number}){{{fields}}}}}"
        )
    result = gh("api", "graphql", "-f", "query=query{" + " ".join(aliases) + "}")
    document = json.loads(result.stdout) if result.stdout.strip() else {}
    data = document.get("data")
    refused = [
        error["message"]
        for error in document.get("errors", [])
        if error.get("type") != "NOT_FOUND" or "issueOrPullRequest" not in error.get("path", [])
    ]
    if refused or not isinstance(data, dict):
        raise ValueError(f"GitHub GraphQL: {'; '.join(refused) or result.stderr.strip() or result.stdout.strip()}")
    states = {
        item: data[f"i{index}"]["issueOrPullRequest"]
        for index, item in enumerate(items)
    }
    return {
        item: state
        for item, state in states.items()
        if state and state["state"] == "OPEN"
    }


def waits(owner: str) -> list[dict]:
    repositories = [
        f"{owner}/{row['name']}"
        for row in gh_rows(
            owner,
            "repo",
            "list",
            owner,
            "--no-archived",
            "--limit",
            "1000",
            "--json",
            "name",
        )
    ]
    screens = [repository for repository in repositories if SCREEN.search(repository)]
    if not screens:
        raise ValueError(f"{owner} に画面のリポジトリ（*-ui）がありません。")

    def issues(screen: str) -> list[tuple[Item, dict, set[Item]]]:
        rows = gh_rows(
            screen,
            "issue",
            "list",
            "-R",
            screen,
            "--state",
            "open",
            "--limit",
            "1000",
            "--json",
            "number,title,url,body,comments,assignees",
        )
        return [
            (
                Item(screen, row["number"]),
                row,
                references(
                    "\n".join(
                        [
                            row["title"],
                            row["body"] or "",
                            *(comment["body"] for comment in row["comments"]),
                        ]
                    ),
                    screen,
                    repositories,
                ),
            )
            for row in rows
        ]

    with ThreadPoolExecutor(max_workers=8) as pool:
        found = [entry for entries in pool.map(issues, screens) for entry in entries]
        named = sorted({item for _, _, items in found for item in items})
        servers = {
            item: state
            for states in pool.map(open_items, batched(named, QUERY_SIZE))
            for item, state in states.items()
        }
    return [
        {
            "key": f"{screen} <- {item}",
            "issue": row["url"],
            "title": row["title"],
            "assignees": [assignee["login"] for assignee in row["assignees"]],
            "server": servers[item]["url"],
            "server_title": servers[item]["title"],
        }
        for screen, row, items in sorted(found, key=lambda entry: entry[0])
        for item in sorted(items & servers.keys())
    ]


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--owner", required=True, help="GitHub の owner")
    parser.add_argument(
        "--out", type=Path, help="結果を保存する JSON ファイル。省略時は標準出力"
    )
    args = parser.parse_args()
    use_harness_account()
    try:
        json_output.emit(waits(args.owner), args.out)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as error:
        print(f"ui-server-waits: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
