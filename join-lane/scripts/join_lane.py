#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Make the agent that runs this the triage lane of the Orca worktree it runs in.

usage: join_lane.py [--spawn-lane PATH] [WORD ...]
  WORD  what the user typed after /join-lane, unchanged. Nothing: the issue or PR Orca links
        to the worktree. A .md file: that brief. GitHub issue or PR URLs (or Backlog view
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

RECORD = re.compile(r"(https://github\.com/[\w.-]+/[\w.-]+/(?:issues|pull)/\d+"
                    r"|https://[\w-]+\.backlog\.(?:com|jp)/view/[A-Z][A-Z0-9_]*-\d+)(?:[/?#][\w./?#=&%~+:-]*)?")


def default_spawn_lane() -> Path:
    if released := os.environ.get("ORCA_BRIEFS_BIN"):
        return Path(released) / "spawn-lane"
    return Path.home() / ".local/share/eotel-harness/current/bin/spawn-lane"


def brief_file(text: str) -> Path | None:
    if not text.endswith(".md"):
        return None
    try:
        path = Path(text).expanduser()
    except RuntimeError:
        return None
    return path.resolve() if path.is_file() else None


def lane_options(words: list[str]) -> list[str]:
    text = " ".join(words).strip()
    if brief := brief_file(text):
        return [f"--brief={brief}"]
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
    head = argv[:2] if argv[:1] == ["--spawn-lane"] else argv if argv in (["-h"], ["--help"]) else []
    args = parser.parse_args(head)
    words = argv[len(head):]
    words = words[1:] if words[:1] == ["--"] else words
    try:
        launched = subprocess.run([str(args.spawn_lane), "--join", *lane_options(words)],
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
    if launched.returncode == 2 and ("unrecognized arguments: --join" in launched.stderr
                                     or "the following arguments are required: --brief" in launched.stderr):
        print(f"担当になれませんでした: この Mac の harness（{args.spawn_lane}）は --join に対応していません")
        print("次の操作: --join に対応した Eotel harness のリリースに更新してから、もう一度実行する")
        return 1
    if result.get("brief_already_delivered"):
        print(f"担当になれませんでした: 指示書は別の agent {result.get('handle')} に送達済みです")
        print("次の操作: 送達先の agent のタブで作業する")
        return 1
    stderr = launched.stderr.strip().splitlines()
    reason = (result.get("why") or (stderr[-1] if stderr else "")
              or f"spawn-lane が終了コード {launched.returncode} で停止しました")
    print(f"担当になれませんでした: {reason}")
    if result.get("next_action"):
        print(f"次の操作: {result['next_action']}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
