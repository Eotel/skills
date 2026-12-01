---
name: go
description: Assign an issue from triage-lead by URL.
disable-model-invocation: true
argument-hint: ISSUE-URL [instructions]
---

# Go

Treat an explicit `/go` (Claude Code) or `$go` (Codex) followed by one issue
URL as a request to assign that issue. Take the URL and any instructions from
the current user message. Answer questions and handle links supplied for
reading or reference as requested. Assign only the explicitly targeted issue.

Read the issue and its latest relevant comments. Preserve the user's added
scope and deliverable, including limits such as investigation and report only.
Before sending or starting work, follow **Assignment brief** in the installed
`orca-session-triage/references/delivery.md` under `~/.agents/skills/`.

For an assignment, follow [the Orca handoff procedure](references/handoff.md).
Reuse the verified owner or workspace and resolve conflicting ownership or
incomplete discovery before starting anything. Report who received the brief,
the workspace or Dispatch, and the verified handoff state.
