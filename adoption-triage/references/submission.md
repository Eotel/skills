# Submit an evidenced proposal

When the failed attempt and the verified correction are available during work, check the [adoption policy](policy.md), existing rules, and matching ledger entries. Use `ledger.py support` for new evidence of a known proposal. For a new remedy, run `adoption-submit submit FILE` with these JSON fields. The skill's standalone CLI is `scripts/adoption_submit.py`.

| Field | Value |
| --- | --- |
| `key` | Stable remedy identifier across sessions, for example `release-ticket/deduplicate-by-date`. Reuse the key when retrying the same remedy. |
| `provider`, `session` | `claude` or `codex` and its conversation UUID for Stop retry. Use `manual` and a review identifier when no client owns the draft. |
| `worktree` | Worktree or project name. |
| `fact`, `proposal`, `reason` | Failed behavior, proposed change, and why it prevents a recurrence. |
| `priority`, `target` | `high`, `normal`, or `low`, and the component that owns the change. |
| `effect_plan` | For a measurable change, supply `after_days` (whole days after implementation), `metric`, and `comparison` (similar successful cases). See [Effect reviews](ledger.md#effect-reviews). |
| `failure`, `resolution` | Distinct short source references with a location or event ID. References may come from different clients. |

`submit` persists the draft before attempting the ledger write. `registered` confirms a new ledger entry and `existing` confirms the same key is already present. `delivery_failed` leaves the draft queued and exits 1. Use `stage FILE` if delivery should wait for Stop or recovery. Drafts belong to the ledger beside the outbox, so keep the same ledger paths across the commands. The Board reads local proposals through its usual ledger view. Other Macs receive proposals through the Board's existing collection.

The Stop command retries drafts for its session. `adoption-submit recover` retries all pending drafts, including manual drafts and drafts whose sessions were interrupted. Both operate on saved proposals and use zero extra model calls. For saved transcripts, select and check the two references before submitting. Use `orca-session-triage/scripts/retro_evidence.py` for bounded local excerpts.

For a daily review use `adoption-submit review YYYY-MM-DD --source LABEL` once the expected sources have been checked. Repeat `--source` for reviewed sources and `--missing` for unavailable or unchecked sources. `status YYYY-MM-DD` reports `reviewed` with `proposal_count: 0` for a completed review with zero submitted proposals. It reports `unconfirmed` when coverage is missing, `pending` for staged drafts, and `delivery_failed` with the affected proposal IDs and errors. The separate `coverage` field retains its value even when delivery fails. The date is JST and `stage` and `submit` accept `--date` for historical reviews.
