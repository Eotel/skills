---
name: join-lane
description: Makes this agent the triage lane of the Orca worktree it runs in, so the lead tracks its reports and the records it owns. Use when the user types /join-lane or $join-lane in a worktree they opened in Orca themselves (Cmd+N), with a first instruction, issue or PR URLs, a brief file, or nothing.
argument-hint: "[first instruction | issue or PR URL | brief file]"
---

# Join lane

`scripts/join_lane.py` runs Eotel harness `spawn-lane --join` from this
worktree. When this agent is the worktree's only agent, it becomes the lane:
the lead sees its reports in the triage inbox, and `topic find <URL>` returns
the worktree for the records it owns. Nothing is sent to another agent.

## Run

Run `scripts/join_lane.py` (path relative to this skill) with what the user
typed after the command as one quoted argument after `--`, unchanged:

    scripts/join_lane.py -- '<what the user typed>'

It needs an Eotel harness release whose `spawn-lane` has `--join`; on an older
one it stops and says to update.

The brief is the issue or PR Orca links to the worktree when nothing is given,
the file when one `.md` brief file is given, a brief naming the URLs when only issue
or PR URLs are given, and otherwise the text as the first instruction (its
issue and PR URLs also become the lane's records). `--help` has the details.

## Then

On success the script prints the lane's instructions: follow them as the
user's request. Report with the `triage-notify` path they name; Orca sets no
`ORCA_BRIEFS_BIN` for an agent it started.

When it stops, it prints why and the next step. Tell the user that, and do not
retry with other arguments or with `spawn-lane` directly.
