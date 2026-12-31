# Retrospective proposals

## During work

When the failed attempt and its correction are verified, submit a proposal
using adoption-triage's `references/submission.md`. Use short references to
the evidence from Claude, Codex, or both. The direct command saves a draft
before delivery. The Harness Stop hooks and recovery service retry the saved
drafts. Their inputs are the draft fields, independent of the conversation
length.

## Historical evidence

For Codex hourly and lead work, the Harness Stop hook saves a reference to
the local rollout. It neither starts a model nor reads the full conversation.
Run `adoption-submit codex-retro sources YYYY-MM-DD` to find rollouts with
completed turns on that JST date. A Stop attempt is visible there only
after the rollout records a successful completion. Cross-check the list
against the scheduled run history and appointed lead. For a backfill,
`--inventory FILE` accepts an explicit `date`, `sessions` (each containing
`session`, `role`, `worktree`, and `path`) and `unresolved` map of source
labels to reasons. The inventory may include worker sessions as well.

Use `scripts/retro_evidence.py PATH --provider claude` or `--provider codex`
to get a bounded page. Use `--match` for a symptom or identifier and `--line`
for a known source reference. To resume the same source and query, save the
`next` value as JSON in a file and pass the file's path as `--cursor`. When a
page returns no rows, the same `next`, and `"remaining": true`, the source
cannot be read further; record it as missing with that reason. Inspect additional references until the failed
attempt and correction can be verified. If a source is unavailable or still
needs review, record it as missing in the daily receipt.

Compare each remedy against `ledger.py list --json` before submitting. Use
`ledger.py support` only for new evidence of a known proposal and
`adoption-submit submit FILE --date YYYY-MM-DD` for a new remedy. Then use
`adoption-submit review` with the sources actually checked and any missing
sources. The Stop source list alone does not establish review coverage.

`retro.py process-once` explicitly processes an item from the historical
hourly queue with bounded evidence in a fresh context. For a transcript
that needs more than one bounded page, select the relevant references and
submit directly. The service continues to reconcile previous adoption and
revocation decisions.

## Daily review

A run started as `/orca-session-triage retro-review` reviews every
scheduled hourly run and lead session of each due JST date. Its precheck,
`scripts/retro_sources.py due`, prints the dates before today, from
2026-12-02 on, that still have an unreviewed source. The run does not receive
that output: run `due` again first, and review the dates it prints, oldest
first. It also reports when an effect review is due, even on a day with no
transcripts to review. Record transcript coverage only for dates before today,
whose records are final. When `due` or
`sources` prints an error, send it with `triage-notify --kind info` and go on
with the dates that can be read.

1. `scripts/retro_sources.py sources DATE` lists the date's sources with
   their `provider`, `session`, `worktree`, and transcript `path`, the labels
   already recorded, and the `unreviewed` labels. The sources are the runs
   scheduled on DATE, runs of the three days before whose transcripts continue
   into DATE, and lead sessions with records on DATE. A run under `absent` started no session
   and needs no review. A run under `running`, listed only on today's date,
   has not finished: leave it out, and a later review reads it.
2. Read each unreviewed source with `scripts/retro_evidence.py PATH
   --provider PROVIDER --date DATE`, as **Historical evidence** describes.
   For lead sessions, read every page again with `--human` to include user
   feedback that does not match the evidence keywords. An enqueue record with
   `origin: unconfirmed` has no recorded input source.
   A run that continues past midnight is read again on each later date for
   that date's records. When a failure's correction, or a correction's
   failure, lies on the neighbouring date, read that part with `--line` or
   `--match` and no `--date`. Hand a source with many pages to a subagent of
   its own, so that its excerpts do not crowd out the other sources.
3. Write each verified failure and correction as adoption-triage's
   `references/submission.md` describes, with the source's `provider`,
   `session`, and `worktree`, and submit it with `adoption-submit submit FILE
   --date DATE`.
4. Record the date with `adoption-submit review DATE`: `--source LABEL` for
   each label in `recorded` and each source read, and `--missing "LABEL:
   reason"` for each source with no readable transcript and each
   `recorded_missing` entry still unread. The record replaces the date's
   earlier one, so it lists them all. When every source left is `running`,
   record nothing for the date.
5. Check that `adoption-submit status DATE` shows `"coverage": "reviewed"`
   or names only those missing sources, and that `delivery_errors` is empty.
   Send one `triage-notify --kind info` with each date's proposal count, any
   missing source, any `running` run left for a later review, and any
   delivery error.

For contracted work, use `inbox --since ISO --work-results` on the controller
to find self-reported results for the period. Search the reported host's
conversation history for the `attempt_id`, using the reported worktree and
the date to locate the transcript. Verify the first decision that diverged
from what was expected, the human intervention and the outcome. Separate
confirmed facts, hypotheses and open questions, and cite transcript locations.
If the transcript is unavailable, treat the report as unverified.
Use the record to improve the workflow. Leave out personal and customer
information and avoid attributing performance to individuals.

A date reviewed before it ended is due again for the runs that came later;
read only those and record the whole list again.

### Review adoption effects

Include `effect_plan` on new proposals submitted in the daily review. Name
the metric, comparable successful cases, and how many days after implementation
the review needs. Record the period needed for the observations.

On each daily review, run `~/.agents/skills/adoption-triage/scripts/ledger.py effect-due` using
the same ledger as the adoption board. Review the due entries even if no
transcript date is due. Use the planned metric and comparable successful
examples to compare the period before and after the change. Check for recurrence
of the original failure, regressions in normal cases and unnecessary blocks
outside the intended scope. Record the effect, evidence,
observation dates and number of comparable observations using
`ledger.py record-effect`. For an inconclusive result, schedule the next review
or record why observation should end. Include the counts and unresolved evidence in
the daily report. See
[Effect reviews](../../adoption-triage/references/ledger.md#effect-reviews)
and [Choosing a remedy](../../adoption-triage/references/choosing-a-remedy.md).

## Existing decision execution

Only short, supported facts about commands, paths, and errors are appended
automatically to `references/observed-triage-facts.md` in the selected skill;
its root `SKILL.md` gets one short pointer. The limit is three adoptions per
local night and three automatic notes per skill. A full skill gets a rewrite
proposal for morning review. Rules about human decisions, destructive actions,
permissions, procedures, and scripts wait for a person.

A lesson about a hard-to-use tool becomes a fix, as `adoption-triage`'s
policy asks: a change to a tool this setup maintains (category `script`) or
an upstream issue for one it cannot change (category `upstream`), with the
workaround as a separate fact until the fix ships. A procedure that a tool's
arguments, defaults, checks, or output could enforce also becomes a `script`
proposal. A fact that names a script in Eotel/skills or
`~/.local/share/eotel-harness/current/bin` is never adopted automatically. An adopted
`script` or `upstream` proposal is not written as a note: the worker records
one `handed_off` execution, and the lane that ships it records `applied`
by sending its done with `triage-notify --kind done --applied <ID>`.
spawn-lane and send record the lane's own `handed_off` when its brief or
message names the proposal ID or the inbox ID of the board's adoption notice;
the worker's `handed_off` alone means no lane holds it yet. The
adoption board tells the triage lead about adoptions made there; whoever
adopts from the ledger command directs the lane.

The worker never commits in the skill source checkout. Each check, it puts
the files it wrote there, and only those still exactly as it wrote them, on
the branch `triage-retro/observed-facts` from `origin/main`, and opens one PR
for that branch when none is open. The branch belongs to the worker, which
rebuilds it with `--force-with-lease`; review fixes go in a separate PR. Once
the PR merges, the worker drops its local copies and fast-forwards the
checkout, or restores them when the fast-forward fails. A failure is logged
as `publish failed:` and noticed once per reason.

The skill list offers Eotel/skills, skills kept in a repository's
`.claude/skills` or `.agents/skills`, and the sources of skills installed by
the user's APM. A skill that APM deployed into a repository or home is written
at the source checkout its `apm.lock.yaml` names under `~/ghq/github.com`,
never at the deployed copy. Like Eotel/skills, that checkout must be on `main`
or `master` with the target files unchanged.

## Comments on decisions

A decision's `reason` from the adoption board is the deciding person's
comment. The worker's own `triage-retro` reasons are not comments.

- **Adopt with a comment:** a separate `claude -p` rewrites the note as the
  comment asks, within one line of 190 characters, and the rewrite is
  written instead of the proposal. The execution's `result` keeps the
  rewritten line; revoking removes that line.
- **Reject with a comment:** the twenty newest such proposals and their
  comments go into the next retrospective's prompt, live or service, so the
  same lesson is not proposed again.
- **Hold with a comment:** the worker writes nothing; the board notifies the
  triage lead.

## Failures

A failed `claude -p` call records its exit code and the `is_error`,
`subtype`, `terminal_reason`, and `result` fields of its JSON output in
`worker-state.json` and `service.log`; authentication errors appear only
there (`subtype` stays `success` on an API error). When the same reason
fails twice in a row, the worker sends one `triage-notify --kind ask --waits-on 指揮`.
`retro.py status` shows `last_failure`. After fixing the cause, run
`retro.py retry --session-id UUID` for each failed session ID.

An adoption or revocation the worker cannot apply is recorded as a `failed`
execution and retried at the next checks. When it stops after the third
failure (a script change stops at once), the worker sends one
`triage-notify --kind ask --waits-on 指揮` with the proposal ID, the target skill, and the
reason.

## Service and morning review

On the Mac hosting the hourly triage workspace, render and activate the
decision service. Before a Claude call needed by an explicit historical review
or a legacy note decision, the worker reads Orca's
`~/Library/Application Support/orca/claude-profiles/selected-host`, uses that
profile with the local `USER`, and removes API credentials from the child
environment. Historical transcripts are under `~/.claude/projects`. Run
`~/.claude/skills/orca-session-triage/scripts/retro_service.py render`
to inspect the user service and `activate` to start it outside Orca tabs.
`activate` refuses to replace a different plist: stop the old service with
`launchctl bootout gui/$(id -u)/com.eotel.orca-session-triage.retro` and move
`~/Library/LaunchAgents/com.eotel.orca-session-triage.retro.plist` aside first.
`status` confirms launchd. The service log is
`~/.cache/orca-session-triage/retro/service.log`. A busy Mac leaves the
session pending for explicit review.
This Mac must be the adoption ledger's configured `decision_writer`; only that
Mac can record automatic adoptions and morning decisions.
If the skill source checkout has a different path, set
`TRIAGE_RETRO_SKILLS_REPO` when rendering and activating the service.

Use the adoption-policy dashboard for morning decisions. `retro.py status`
shows queue and proposal counts. `retro.py process-once`
processes at most one pending session when the load permits.

The daily review runs on the same Mac, in a workspace of its own beside the
hourly one, so its turns never count as hourly turns. Create its automation
once with that workspace's path. `due` leaves out the dates before
2026-12-02, when the historical hourly queue still received the runs:

```bash
orca automations create --name "adoption daily review" --provider claude \
  --workspace path:WORKSPACE --fresh-session \
  --trigger daily --time 05:30 --timezone Asia/Tokyo \
  --precheck '~/.claude/skills/orca-session-triage/scripts/retro_sources.py due' \
  --precheck-timeout 120 --prompt '/orca-session-triage retro-review 報告は日本語で。'
```

Automatic changes in the skill source checkout require the normal Eotel/skills
PR, merge, and Mac-family installation before all Macs receive them. Review
the overnight skill diff before committing. Project-specific destinations
must follow their repository's AGENTS.md and CLAUDE.md before any commit.
