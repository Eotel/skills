# Orca handoff

Use the installed `orchestration` skill and its version-matched Orca guide.

1. Check `orca reference find` and the lead's existing assignment records for
   the exact issue on the relevant hosts. Use the lead's `topic find` records
   for its configured Backlog space, whose URLs Orca's reference lookup
   rejects. Confirm current ownership from assignment evidence and recent
   activity.
2. Reuse a verified owner with `orca orchestration send`, addressing its
   Dispatch when available. If the workspace holds existing work and has no
   agent to receive it, use `orca orchestration worker-start` in that
   workspace. Start in a new worktree in the resolved repository only when
   no existing owner or workspace holds the task. Put the exact issue in
   the task title and brief so the lead can find the assignment again.
3. Read the Orca receipt. For a start without observed input, use the
   Dispatch's `worker-show` and the guide's recovery instructions. For an
   existing owner, a message ID confirms acceptance by Orca. Confirm pickup
   from the recipient's acknowledgement or bounded worker/agent output when
   available. Report queued or unconfirmed delivery accurately, and follow
   the receipt's recovery instructions before any retry. Let Orca wake the
   lead for supervised results.
