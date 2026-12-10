#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Make the agent that runs this the triage lane of the Orca worktree it runs in.

usage: join_lane.py [--spawn-lane PATH] [WORD ...]
  WORD  what the user typed after /join-lane, unchanged. Nothing: the issue or PR Orca links
        to the worktree. One .md file: that brief. GitHub issue or PR URLs (or Backlog view
        URLs) only: a brief that names them. Any other text: the first instruction, with the
        URLs in it also passed as the lane's records (--topic).
  --spawn-lane  Eotel harness spawn-lane (default: $ORCA_BRIEFS_BIN/spawn-lane, else
        ~/.local/share/eotel-harness/current/bin/spawn-lane; Orca sets no ORCA_BRIEFS_BIN
        for an agent it started).
Prints the instructions the lane follows and exits 0, or prints why spawn-lane stopped and what
to pass, and exits 1.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

RECORD = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/(?:issues|pull)/\d+|https://[\w-]+\.backlog\.(?:com|jp)/view/[A-Z][A-Z0-9_]*-\d+")


def default_spawn_lane() -> Path:
    if released := os.environ.get("ORCA_BRIEFS_BIN"):
        return Path(released) / "spawn-lane"
    return Path.home() / ".local/share/eotel-harness/current/bin/spawn-lane"


def lane_options(words: list[str]) -> list[str]:
    text = " ".join(words).strip()
    brief = Path(text).expanduser()
    if len(words) == 1 and brief.suffix == ".md" and brief.is_file():
        return [f"--brief={brief.resolve()}"]
    records = list(dict.fromkeys(RECORD.findall(text)))
    options = [f"--topic={record}" for record in records]
    if RECORD.sub("", text).strip(" \t\n,、"):
        options.append(f"--prompt={text}")
    return options


def outcome(stdout: str) -> dict:
    for line in reversed(stdout.splitlines()):
        try:
            result = json.loads(line)
        except ValueError:
            continue
        if isinstance(result, dict):
            return result
    return {}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--spawn-lane", type=Path, default=default_spawn_lane())
    head = argv[:2] if argv[:1] == ["--spawn-lane"] else argv[:1] if argv[:1] in (["-h"], ["--help"]) else []
    args = parser.parse_args(head)
    try:
        launched = subprocess.run([str(args.spawn_lane), "--join", *lane_options(argv[len(head):])],
                                  capture_output=True, text=True, check=False)
    except OSError as exc:
        print(f"担当になれませんでした: spawn-lane を実行できません（{args.spawn_lane}: {exc.strerror}）")
        print("次の操作: spawn-lane のある指揮の Mac（Eotel harness の controller）で実行する")
        return 1
    sys.stderr.write(launched.stderr)
    result = outcome(launched.stdout)
    if result.get("joined"):
        print(result["instructions"])
        return 0
    if result.get("brief_already_delivered"):
        print(f"この作業場は担当になっています（{result.get('handle')}）。指示書 {result.get('brief')} に従って進めてください。")
        return 0
    reason = result.get("why") or launched.stdout.strip() or f"spawn-lane が終了コード {launched.returncode} で停止しました"
    print(f"担当になれませんでした: {reason}")
    if result.get("next_action"):
        print(f"次の操作: {result['next_action']}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
