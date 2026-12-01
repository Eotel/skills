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

Use the installed `orchestration` skill and its version-matched Orca guide:

- Check `orca reference find` and the lead's existing assignment records for
  the exact issue on the relevant hosts. For the configured Backlog space,
  check the lead's `topic find` records as Orca's reference lookup does not
  resolve those URLs. Verify that a match owns the current work. A reference,
  workspace, or prior writer alone does not establish ownership.
- Reuse a verified owner with `orca orchestration send`, using its Dispatch
  ID when available. If the workspace holds existing work and has no agent
  to receive it, use `orca orchestration worker-start` in that workspace.
  Start a new worker in the resolved repository only when no owner or
  existing workspace holds the task. Resolve conflicting ownership or
  incomplete discovery before starting anything. Put the exact issue in
  the task title and brief so the lead can find the assignment again.
- Read the Orca receipt. For a start without observed input, use the
  Dispatch's `worker-show` and the guide's recovery instructions. For an
  existing owner, a message ID confirms acceptance by Orca. Confirm pickup
  from the recipient's acknowledgement or bounded worker/agent output when
  available. Report queued or unconfirmed delivery accurately, and follow
  the receipt's recovery instructions before any retry.

Report who received the brief, the workspace or Dispatch, and the verified
handoff state. Let Orca wake the lead for supervised results.
