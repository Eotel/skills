# Hourly run

An Orca automation starts hourly triage every hour in the
triage workspace. The automation's session leads triage unless another tab is
explicitly appointed lead. The unfiltered
`watch-inbox` runs as a macOS user service outside Orca tabs; owning a watch no
longer appoints a lead. A `--only` watch receives selected lanes' reports.
The triage workspace holds scheduled-run tabs only. Start requests outside the
hourly sweep in a different workspace, so they cannot hold the next run.
Read `references/hourly-state.md` for decisions shared across fresh sessions.
At the start of each run, use `scripts/inbox_read.py read --brief` to see new
inbox entries in append order. `--brief` keeps `ask` and `done` in full and
shows the first 160 characters of each `info`; use `read` without it when the
full context of an `info` is needed. Both modes leave the cursor unchanged.
For a large inbox, `read --summary` shows each entry on one line with its
`id=` and the first 160 characters of its text, and `read --id ID[,ID]` prints
only those entries in full, wherever the cursor stands (an acknowledged one is
marked 既読). Every read marks answered asks and questions with
「回答済み（MM/DD HH:MM・how）」: do not hand them off as open. Answers use
`~/.cache/orca-briefs/ask-answers.jsonl` through the board component; its storage
modes are in `references/hourly-state.md`. When a scheduled
run of this workspace due after this tab's run began, or the precheck skipped
one because this run was still working, `read` first prints a 「注意:」 line
with that run's time, status, and pane: the later run owns the read position
and the handoff, so leave them to it. An id may be its first 8 or more characters, as handoffs and
`~/.local/share/eotel-harness/current/bin/inbox` print it; one naming several entries lists them
and prints nothing. `read --text WORD` searches every entry's whole text and
structured questions, ignoring case and wherever the cursor stands, and prints
each match's header (time, kind, host, source, `id=`; 既読 when acknowledged)
with the lines holding WORD: search with it rather than in the 160-character
summary, which cuts words. Read a long inbox this way rather than cutting the output,
and read past entries by time or worktree with `inbox --since`. `--kind ask,done` filters by type, and
`--source skills/triage-request-ledger` filters by the displayed
`repo/worktree` (older entries without a repo use their worktree). A worktree
name alone, as backlog-watch prints it, also reads its `repo/worktree` when one
repo has it; a source no entry has names the near ones on stderr. A read with
`--kind`, `--source`, `--id`, or `--since` prints no `NEXT_OFFSET`, so an entry the filter
hid is never acknowledged: acknowledge from an unfiltered read. `--text`
prints none either.
After handling the entries, pass `NEXT_OFFSET` to
`scripts/inbox_read.py ack <NEXT_OFFSET>`. The scheduled run owns the default
`~/.cache/orca-session-triage/inbox-read.offset` cursor. Only the latest
scheduled triage tab may acknowledge that cursor; a run Orca marked
`dispatch_failed` on a restart still counts while its tab is connected. An older tab must
leave new inbox entries unacknowledged for the current run; it can finish without handling
them. After the Mac sleeps, several scheduled tabs run at once: a refused `ack` names
the run that owns the cursor (scheduled and start times, status, pane, and session). The separately
appointed lead in a separate worktree (currently `triage-lead` on the local
Mac) reads with
`TRIAGE_READ_OFFSET="$HOME/.cache/orca-session-triage/lead-inbox-read.offset"`
on both `read` and `ack`. When appointing a lead, hand over the unresolved
decisions first, then initialize that cursor once with the same environment
variable and `scripts/inbox_read.py initialize`. The command refuses to replace
an existing cursor; never reset it to skip unread entries. Record the appointed
worktree with `~/.claude/skills/orca-session-triage/scripts/hourly_state.py
appoint-lead --worktree <the lead's worktree>`.
Neither tab advances the other's cursor. Both see every
entry, but the lead owns answers to `ask` and directions to lanes. The hourly
run uses `info` and `done` for its sweep and sends unanswered `ask` entries
from other lanes to the lead in one handoff. It does not reforward its own
handoff entry. The lead checks inbox IDs and shared hourly state
before answering so a later hourly handoff cannot repeat an answered question.
The lead may read `info` and `done` for context but leaves the scheduled sweep
to the hourly run. The lead watches new reports with a background Bash command
(`run_in_background`) running
`TRIAGE_READ_OFFSET="$HOME/.cache/orca-session-triage/lead-watch.offset" scripts/inbox_read.py watch --exit-on-event`,
and starts it again each time it ends, after reading the output file its
completion notice names (the notice carries no output). A Monitor stops after
30 minutes at most, `persistent` included; in a local session a background
command has no deadline and wakes the tab when it exits. With `--exit-on-event`
the watch lets a done, a waited info, a reminder or 伺い中 wait up to 10 minutes for the
next notice, so one wake covers several; a new ask or board answer switches to the short batch interval.
Initialize `lead-watch.offset` once. After reading a watch's output, run
`TRIAGE_READ_OFFSET="$HOME/.cache/orca-session-triage/lead-watch.offset" scripts/inbox_read.py watch --acknowledge`
in the same Orca terminal before restarting the watch. A replacement terminal skips acknowledged
shared notifications, reminders and claim notices. It still checks for replies to its own sends.
Unacknowledged notifications can appear again after handover.
One watch per terminal can run at a time.
Claim a question before presenting it. Only the terminal that acquired the claim can proceed.
When the lead's watch stops with unread asks, the hourly run may claim them.
`claim --take-over` can also take an unread ask claimed by the lead for at
least 15 minutes. Recent lead sends to an ask's source still block its claim
if sent at or after the ask.
Confirm each recorded ID in the output before presenting a batch. Exit 2
indicates a partial batch and exit 1 indicates that every claim was refused.
It prints every new `ask`, board answer (`info` with `step=board-answer`) and `done`, whatever its source, as a summary line;
each `info` the lead waits on, with why: from a lane held until the lead's release
signal (`send --hold-until signal:<the lead's handle>`), or a lane's first report
since the lead sent to it; and `unanswered <n> min: <line>` once per ask left
unanswered for 15 minutes. The lines that come within 30 seconds go out as one
line, and the command ends there.
Being read is not being answered. `send --decision <answer> --ask <id>[:<n>]`
records the ask (or one of its questions) answered once the send lands (the
id's first 8 or more characters will do, as for `read --id`). When a later ask
of the same lane withdrew every question given (`triage-notify --withdraws`),
it sends nothing and names that ask: answer the newer ask instead;
`scripts/inbox_read.py answered <id> --note <why>` records one answered another
way (on another Mac, by the user in the lane, or no longer asked), and
`open-asks` lists the rest apart from handoffs, oldest first (`--json` for other tools; the board
reads it). It first records answered each board adoption notice whose proposals
already have a lane in the ledger, naming the lane on stderr; `~/.agents/skills/adoption-triage/scripts/ledger.py owner
<proposal id>` shows a proposal's lane, brief, and whether it is done.
With an ID and no answer options, `answered` prints the current status and
exits with code 2. To reopen an ask that was marked by mistake, use
`scripts/inbox_read.py answered <id> --undo <reason>`. It appends the reason to
the history. Answers submitted through the board or a terminal and recorded
handoff decisions are protected.
For the lead, `open-asks --undelivered` lists confirmed Board delivery failures
with the exact answer and either a `send --ask … --decision-from-board` command
or instructions to record a new answer.
`watch` reminds the lead once a failure has been pending for 15 minutes.
Questions with unconfirmed delivery remain in the regular list. Confirmed failures
leave the lead's list when the answer arrives or the lead records it as answered.
Resending part of an ask requires a `send` release that accepts numbered question references with `--decision-from-board`.
A resend command uses the same question scope the board saved. If a combined answer
contains questions already settled or superseded, record the answer for the remaining
questions separately on the board before resending.
`stale-asks` and `waiting-list` show confirmed failures under 回答済み・未配信.
`inbox_read.py claim` refuses questions in that section and prints the resend command or instructions to record a new answer.
When only part of an ask has a confirmed failure, use the question numbers to claim its unanswered questions.
`scripts/retro.py status --pending` lists undecided proposal IDs, titles, and
waiting minutes. `~/.agents/skills/adoption-triage/scripts/ledger.py list` prints one proposal per
line; `list --json` returns `{"items": [...]}`, each keyed by `proposal_id` (its `id` is the
proposing row's UUID). `list --json --id <proposal id>[,…]` (8 or more characters each) returns
only those proposals, with their decision times.
Before either tab asks the user an inbox ask itself, it records that with
`scripts/inbox_read.py claim <id>[:<n>],… --by <its worktree name>`.
Claims use `~/.cache/orca-briefs/ask-claims.jsonl` through the same component,
separately from answers. Ask only the IDs reported as recorded. Use
`--take-over` once the previous claimant is known to have left the ask
unpresented. `open-asks`
then marks the ask 伺い中 with who and since when, the lead's `watch` prints the
claim once and stops reminding of it, `questions` leaves the claimed questions
out of its batch (listing them under `claimed`), and `stale-asks` names the
claim on the ask, so the other tab does not ask it again. `open-asks` and
`stale-asks` read that owner's current lead-state: with no unanswered provider question
and a turn that ended over fifteen minutes ago, they show
「伺っていない（claim のみ、N 分）」. Inspect that state before taking over.
Asks from before the record began stay open until the lead marks
them: check `open-asks`, then `answered --before <ISO time> --note <why>`.
It marks only the asks an answer after them proves answered: a lead decision
or an AskUserQuestion answer (in the transcripts of the current directory's
worktree and each `--asked-in` worktree) that names the ask's id or quotes each
open question, or a delivered answer. It names the rest with the answers that
mention only the lane or its PR numbers: confirm each one, then mark it by id.
When rephrasing a lane's question for AskUserQuestion, include its ask ID in the
question. Use `<ask id>:<number>` for a specific question in a multi-question ask.
The lead asks on Orca Board with `triage-notify --kind ask --waits-on 三浦さん --questions`.
Split multiple selections into single-choice questions. Leave a lane’s answerable ask on the board.
For an ordinary ask that requires the user's decision (for example a production write),
a missing `waits_on` labels it as waiting on the lead even when the board can accept an answer.
Use `send "$handle" --file "$request"` without `--ask` to request
re-registration from its author. State that this grants no approval. The author checks that
the ask is still open and runs `triage-notify --kind ask --waits-on 三浦さん --withdraws "$id" --questions "$questions" --file "$body"`
with the original text and choices. For partially answered asks, replace only the remaining parts by ID.
To add advice to the current ask, run `python3 ~/ghq/github.com/Eotel/orca-board/orca_board/commitments.py annotate "$id" "$note"`.
For a formal Backlog posting confirmation (`backlog_report` phase `review`),
collect the posting decision and the separate supplement answer together.

- **Orca Board posting confirmation.** Have the user submit both answers from
  the confirmation detail screen. For `backlog-post` to accept the
  `orca-board backlog review` record as approval, the review ID and digest must
  match the confirmation, both answers must be valid, and the posting decision
  must be `この内容で投稿を許可`.
- **Hourly Claude tab.** Use a worktree listed in `approval_worktrees`, even
  while the lead watch runs. Claim the original questions with
  `scripts/inbox_read.py claim "$id" --by triage-hourly` and send the scheduled
  handoff. Pass the JSON line printed for the pair directly to AskUserQuestion.
  To retrieve the pair again, use the `questions` array from
  `scripts/inbox_read.py questions --id "$id" --by triage-hourly`.
  `backlog-post` checks the answers in the authorized worktree's transcript.
  Keep the question text, option labels, and `multiSelect` exactly as printed
  and omit any `後続` citation. The AskUserQuestion hook rejects mismatches and
  names the question to ask. For this tab, follow the paired-question handoff
  below.

If the Backlog confirmation includes a separate question for additional instructions, use both
questions in a dedicated Claude Code AskUserQuestion call and relay the two answers with their
question numbers. The Codex question reader lists these confirmations under
`claude_only_backlog_reviews`. A request to change the post or a condition on posting belongs in the approval
question's hold response. If only one answer was recorded, or `inbox questions` reports
the confirmation under `incomplete_backlog_reviews`, have the author withdraw the entire
confirmation and prepare it again.
When `send --ask` delivers an answer, it records the same answer and time in
each hourly question whose `covers` names that ask and each known
`answer:<lane>::<ask id>` decision key. Numbered answers settle only the
questions they cover; a whole-ask question waits for every part. A correction to one part
updates that part even after the whole ask was delivered. The inbox keeps delivery history
and reuses the recorded wording and time when the same session relays it.
For a handoff with decision keys, `scripts/inbox_read.py answered` counts
explicit decisions recorded after the handoff. Supply the remaining keys with
`--decision KEY=ANSWER` or `--decision-file FILE` in the JSON Lines format of
`scripts/lead_decisions.py record-many`. If any are missing, the command prints
a template path and retry commands without recording answers.
Replaying a file without timestamps for the same handoff preserves later corrections.
If a related hourly question already has an answer, correct it first with
`scripts/hourly_state.py answered` and `--replace-reason-file`. Then update the handoff
with `scripts/inbox_read.py answered` using `--decision KEY=ANSWER` or a new `decided_at` in the file.

For a decision from before delivery provenance was recorded, a matching `send --ask` entry
with the same answer and timestamp identifies an automatic decision. If the logs do not establish
that match, correct the decision explicitly with `lead_decisions.py record --decision KEY --answer-file FILE`.
Check the original reply and the current decision before recording the correction.
A note alone remains a candidate in `lead_decisions.py unanswered`; it does
not settle a decision. Use `--handed-off-file`, `--handoffs-dir`, and
`--state-file` when working with isolated records.
A report pulled late from another Mac is still shown even
if its original timestamp is old. The watch and notification services each
keep their own cursor. The watch's output is in
`~/.cache/orca-briefs/triage-watch.log` for diagnosis.
The Stop hook keeps the current scheduled run open while an `ask` is past the acknowledged
cursor, including on a repeated stop. Read it, handle it or hand it to the
appointed lead, then ack the reader's `NEXT_OFFSET` before ending the turn.
An ask the triage workspace sent from this Mac (the run's own handoff) does not
count.
When an improvement has both evidence references, submit it during the run
as `references/retro.md` describes.
For a retrospective on completed Codex hourly or lead turns, use the
completion sources in `references/retro.md`.
A `pgrep -f` loop that matches only wait shells in this scheduled tab keeps
the turn open. Send the PIDs and commands to the lead. Verify the processes
belong to this run before addressing the wait. When a previous turn ended
and Orca still counts its shell as working, precheck includes the same
diagnostic.
The chezmoi-managed Claude Code settings register `scripts/stop_check.py` as
an AskUserQuestion PreToolUse hook. It applies in the hourly workspace and the
appointed lead's workspace even when this skill is not active. It matches inbox
question headers and the recorded questions' `covers` keys. An answered ask,
another workspace's claim, or another tab's unanswered hourly question blocks
the call, naming the question, workspace, and time. Direct input in the asking
lane's tab on this Mac after an open ask blocks once per ask and prompt timestamp.
The hook treats a direct choice as an answer when the input matches one option
of exactly one pending single-select question in that tab. It accepts a bare
choice or `/ship A` when the choice is `A`. The Board digest and `inbox open-asks`
record choices from local transcripts. The controller imports choices from
reporter Macs when it pulls their inboxes. Keep the original header,
options, and a shared source link or the ask ID when rephrasing a question.
A question no header or option ties to an ask is bound, and claimed, when it
holds the ID (8 or more characters) of one open ask, or shares an issue key or
holds the worktree name of exactly one open ask; one with several questions
open needs `ask <ID>:<n>`. When several open asks share them, the hook asks to
cite one ID or `inbox claim` it first. When the same lane sent an ask after the
bound one, the hook blocks once with the later ask's ID and first line; citing
it as `後続 <ID>` passes and keeps the question on the bound ask. Two IDs cited
without `後続` leave the question unbound. `read --id` and `open-asks` print the
same lane's later asks, dones, and infos under each ask as `後続:` lines
(`followups` in `--json`).
For Backlog posting confirmations, submit the approval and supplement exactly
as printed by `inbox_read.py questions`. Both can share a Claude Code question
screen with other asks. A replacement confirmation or withdrawal closes the
previous confirmation. After the screen records both answers, the inbox
closes the ask automatically. `inbox_read.py answered <ID> --note <why>` also acknowledges
the recorded pair without adding a new answer.
For other replies, have the lane record the answer with
`triage-notify --answered <id>[:<n>]` as the hook reason indicates.
Its own claim and the current tab's question record permit the call. Keep the
appointed lead current with `hourly_state.py appoint-lead`.

The same settings register `scripts/lead_compact.py` for PreCompact,
SessionStart (startup and compact) and PostCompact, so the appointed lead keeps
its commitments through a summary. In the lead's session only, PreCompact asks
the summary to keep what the board records by id and everything else verbatim,
SessionStart prints `orca_board_commitments.py digest --max-tokens 3000`, and
PostCompact saves the summary with `orca_board_commitments.py save-summary`.
Other sessions get nothing. When the board cannot be read, the lead gets one
line naming the command to run by hand.

Before AskUserQuestion in the hourly workspace, the same hook refuses the call when any question's text, options and descriptions hold
no kana or kanji. While another tab is appointed lead (`hourly_state.py
appoint-lead`), it also refuses a question asked before this run sent its
handoff (`handoff.py last` older than the run's start): a question stops the
turn, so send the handoff first. With no lead, the run asks the user itself.
After AskUserQuestion, a PostToolUse hook in the same script names each answer
whose chosen option sends something out (a post, merge, send, push, or
production change) while the same question carries a note. Check how to read
the choice and the note with the user in one question before handing it to a
lane as permission; the hook does not judge whether they disagree. Record the
checked answer with `hourly_state.py answered --replace-reason-file`. The
same hook names each answered question whose inbox ask (the one showing it, or
the ask of an unanswered record with the same wording or made in this session
just before this call) a later ask of the same lane withdrew, or names while
repeating its question or header. Read that ask's text
and choices and check the answer still fits before recording and relaying it.
While the Mac's 1-minute load is above 300, a PreToolUse hook
(`scripts/bash_timeout.py`) raises each Bash call's timeout to 600000 when it
has none or a shorter one, so a tool that runs past the default 120 seconds
stays in the foreground and its output is read in place. Do not add the timeout
by hand.

## Decisions for the user reach the board as asks

The board lists only `ask` entries; an `info` never appears there. Save the
customer reply draft with `customer_reply_queue.py record` before asking for approval.
A draft or an unanswered item that waits on 三浦さん goes out in the same run as
`triage-notify --kind ask --waits-on 三浦さん --questions …`, reusing the ID of
an existing ask or decision key, and its ID is recorded with
`customer_reply_queue.py present --channel board_ask --ref <ask id>`. For a
`waiting` customer item whose `next_owner` contains `三浦` or `miura`
(case-insensitive), both the save command and the Stop hook accept only
`board_ask` or `ask_user_question`. A `reply_draft` also accepts
`backlog_prepare_report`; `report` alone is refused until 三浦さん has answered that
draft. Put the list itself in the run's report and
the decision in the ask. A record that is not a question (a login-expired
notice, for example) is never an item in the presented records.

## In the run

At the start, run
`~/.claude/skills/orca-session-triage/scripts/hourly_read.py`.
It runs cleanup, lead-state, open-asks, unanswered decisions, pending hourly
state, the last handoff, scan, backlog-watch, Asana status, topic checks,
tracker gaps, project exceptions, and the screen issues waiting on a server
(`ui-server-waits`) in parallel. After a successful scan it runs stale-asks,
requests-needing-owner, and pr-followups against that scan. Each invocation
prints its unique directory under `~/.cache/orca-session-triage/reads`
and writes `results.json` there; its last line prints that path and shape.
`results.json` is a JSON array (not an object) with one record per command,
each with the keys `name`, `command`, `exit_code`, `stdout` and `stderr` (paths
of the command's output files), `result` (the path of its JSON result, or
null), `error`, `retry`, `compared_to`, `changes`, `read_at` (Unix seconds),
`next_offset`, `gh_warning`, `started_at`, `finished_at` (Unix seconds),
`elapsed_seconds`, `sleep_seconds`, and `outcome`. A wall-clock gap over 60 seconds
relative to monotonic time is an estimate of sleep. Clock adjustments can also
cause a gap. A retry keeps the first estimate in `retry.first_sleep_seconds`. A topic check that compares every record and
finds differences exits 1: its line reads
`topic-check: 食い違い N 件（読み取りは成功）`, its `outcome` is `drift`, and the
read counts as completed. Any other nonzero exit is a failed read. At startup
the command reads the effective API login with `gh api user --jq .login`. The
scripts that read GitHub use the installed harness to run gh as Eotel, whichever
account is active; without the harness they use the active account. A login other
than Eotel or a failed lookup appears at the start of standard output and on the
GitHub reads in `results.json`. Standard output lists
the exit codes, one line per open ask, the stale-asks summary, and the read
directories used for comparison. Both ask results retain their JSON files.
At a one-minute load above 300, each command gets 2.5 times its normal timeout.
A timeout stops the command's process group. A command that exits 124 at high load
runs once more with that timeout. A scan that exits 124 at any load retries once if
the connection to GitHub responds.
Backlog Watch keeps exit 124 when its notification cursor advanced or could
not be checked. Its initial output remains available.
The record retains the original and retry output, timing, and exit codes.
If the scan times out and cannot be recovered, the output shows an
`--resume-scan` command that runs the followups against a complete saved scan.
Inspect every nonzero or
skipped exit status before using the results.
If Claude Code moves the command to the background, wait for its final
`results:` line before consuming the read.

After publishing that line, the reader starts `close-finished` in a separate
process using the same scan. The `close-finished` record in `results.json` links
to `cleanup-result.json`. While cleanup runs, the file contains `status: running`,
the worker PID, start time and log path. The worker replaces it with the final
exit code and timing. Run
`"$hourly_read" show cleanup-result --dir "$hourly_dir" --wait 360` to wait
up to 360 seconds. Exit 3 means the result is pending. Exit 1 means cleanup
failed to start or finish, or the result could not be read. Exit 0 with
`status: skipped` means another cleanup held the lock and this run did no cleanup. See
`cleanup-summary.log` for the summary and
`close-finished.stdout` for individual outcomes and the deferred count.
`close-finished.stderr` records exclusions for open board items. The cleanup
process writes `cleanup-ask.md` and `cleanup-ask.json` from the saved scan
and the available cleanup outcomes. It rechecks current board protections before
including a worktree in either file. If the board check fails, the run records
the error in `cleanup-result.json` and does not publish a cleanup ask.
`cleanup-summary.log` also reports the number of worktrees Orca lists beside the
number of checkouts under `~/orca/workspaces`. Report both numbers: a checkout
made with `git worktree add` is missing from Orca's list, and cleanup leaves it.
`hourly_read.py show cleanup-ask` reports a running worker before selecting
the latest completed cleanup. With `--dir` it uses that run and exits 3
for a pending result or lock contention.
An overlapping run leaves the previous completed cleanup available. Group the
remaining requests into one ask for Miura-san and include the recommended
choice first. See `cleanup.md` for the checks performed before closing tabs or
removing worktrees.

For an individual read, `inbox_read.py open-asks --out FILE`,
`handoff.py lead-state --out FILE`, and `hourly_state.py stale-asks --from
SCAN_JSON --out FILE` publish complete JSON atomically without stdout.
`open-asks --out` implies JSON. `stale-asks --summary` is a separate text mode.
To inspect saved results, run `scripts/hourly_read.py show NAME [--state STATE] [--key KEY]`.
Completion lines use filenames relative to the run directory shown at the top.
Run the two assignments at the end of the report once, then copy the command
after `|` to inspect a saved file from that run with `--dir`.
Without it, `show` uses the current run. Each line gives the key, state, JST
timestamp if recorded, and the first 160 characters.
For `show open-asks`, each line gives the ID, JST timestamp, source, addressee
and message preview. For other commands without a summary, use the name in
`results.json` to display the saved JSON or standard output. For example,
`scripts/hourly_read.py show inbox` displays the saved messages.
For `ui-server-waits`, `tracker-gaps`, `project-exceptions`, and `unanswered`,
use the same command. The first line lists new and gone keys when the run
recorded them. Use `scripts/hourly_read.py show customer-reply-candidates --key KEY`
to see the full saved draft, answer, and presentation history for one issue.
`show unanswered` counts settled decisions. Use `--state settled` for their
answers or `--key KEY` for one decision.

`scripts/scan_sessions.py --summary` lists unfinished local worktrees with connected
tabs and no observed Claude or Codex process in the worktree. The screen state,
latest reply, and open questions or holds help identify which tabs need attention.
Older scans without process observations cannot supply this list.

`cleanup_hourly_tabs.py` checks Orca's run, terminal and agent records before closing previous
scheduled tabs. Each per-tab `keep` or `closed` line includes the run's scheduled
and start times in local time (`scheduled`, `started`; `-` when unknown).
Workspace tabs without a matching run stay open with `keep: …: run の記録に無い`,
except one whose agents are done, whose rendered screen ends on a usage-limit
notice followed by the turn-end line with no reply between, whose composer is
empty, and that has printed nothing for `--min-idle-minutes`: a run the limit
stopped at once leaves no run record, and that tab is closed.
It keeps a tab if its turn or background work is active, a
question from that tab (or one without a recorded owner) is unanswered, its
latest conversation has an unanswered AskUserQuestion or no final message, its
transcript is missing or active within five minutes, or its rendered screen
shows a nonempty input field, or Orca reports a `draft` without
`draftIsSuggestion: true`, even when the rendered input field is empty. A tab
kept after a screen read shows `draft_text` and `composer_empty`. A failed
`worktree ps` is retried once after two seconds; a second failure keeps the
tabs and prints Orca's stderr.
When the only blockers are an old AskUserQuestion selector and its missing
final message, cleanup checks the entire batch against hourly state. Only when
every question is recorded and answered or withdrawn does it send Esc and
「別のタブで答え済み」; if Esc uncovers a draft, it sends nothing more and keeps
the tab. It then requires a started and ended response, idle agent state,
settled questions, and a fresh empty composer before closing. A missing record
or unconfirmed response keeps the tab.
Before closing a tab, it prints each
line of its final message that asks the user something as
`carry: HANDLE: LINE`; add each to this run's list of what awaits the user
(the handoff, when another tab leads). When Orca has no provider session ID,
the script requires one transcript whose scheduled prompt matches the run's
start time. When a run has no pane key, cleanup matches a connected tab by
the provider session ID and transcript saved by Orca's agent hooks. It requires
a unique match and a live agent record for that pane. If several connected
tabs share the conversation, only a pane explicitly named in the run can
close. For a detached tab
(`orphaned`), the saved pane record and matching transcript suffice.
The latest run, tabs with an open inbox ask or active hold, and interrupted
sessions stay open. Each tab gets one
`closed:` or `keep:` line with the reason. Inspect `keep:` output and retry on
a later hourly run; leave the workspace open.

In every hourly run, run the Asana 99 sweep as `asana-pr-review` describes and
read its `asana99_status.py` 「次の一手」,
including when `--judged` hides unchanged differences. A 「レビューの番」 row
identifies a PR waiting for Miura's review. Run independent review at merge time
under the shipping workflow. A 「指摘対応担当」 row is an Open PR
of ours with requested changes not yet addressed and no live agent in a
workspace linked to it: it needs a lane, started with
`spawn-lane --topic <PR URL>` so later sweeps see the lane as 「指摘対応確認」.
A 「指摘対応確認」 row needs a check that the linked lane is working on the
changes. A 「再依頼確認」 row is an Open PR that Asana marks 指摘対応済み（未承認）
while its task is still assigned to the PR author: check that the reviewer was
requested again, and assign the task to that reviewer. A 「答えと違う」 row is a
lead answer whose recorded value Asana does not hold: write the answer with
`asana_pr.py ensure`.

In every hourly run on a Mac that has `~/.local/share/eotel-harness/current/bin/topic`, run
`topic check --all --drift`. The hourly summary lists each drift with its URL,
the difference, the workspace, and the repair command. Judgment-only and
check-only records appear in the totals. The writer fixes its own drift: never route a row to the user. A row
without a live writer goes to the lead.

In every hourly run, read `tracker-gaps.json` (`project-status --gaps --json`).
Each row in `gaps` is an item of a registered project assigned to the user (a
Backlog issue, a GitHub issue, an Asana task) that a workspace started but left
未対応, or left without the fields the shared rule asks for at start and finish
(`missing`: start date, due date, estimated or actual hours, or the issue's
「予定」 and assignee). `workspace` and `host` name the workspace that worked on
it; `fix` is the command that fills it. The workspace fixes its own item,
counting the user's own time as the shared rule says: never route a row to the
user. A row whose `workspace` is null, or whose send fails because the
workspace has no agent, goes to the lead.

`new` and `gone` compare gap keys with the most recent successful tracker-gaps
read under the same output root. A current `tracker:<key>` decision starting
with `放置:` marks a gap `ignored` and preserves the decision text and time.
Leave marked items with their recorded decision.
With a Harness release whose `project-status --gaps --json` returns
`backlog_deadlines`, the standard output lists overdue issues, deadlines up
to three days away, and deadline changes made by someone else in the last
24 hours. Use these alerts in the hourly report. Route tracker fixes from
the `gaps` rows.

`project-exceptions.json` (`project-status --portfolio --json`) holds the
exceptions of every registered project: requests with no issue (`unfiled`),
started work with no movement for 48 hours (`stale`), and trackers that
disagree with a done report (`mismatch`). The standard output gives the total
and each count that rose since the last successful read on the line
`最終報告に書く案件の例外`. Copy that line into the final report, including when
no count rose. For a count that rose, run `project-status <project> --json`:
each row under `起票漏れ`, `stale`, and `完了の食い違い` has the command that
resolves it in `fix`. Resolve what the lead can before asking the user. `unmatched` holds the requests with no project.

`disk-writes` prints what this Mac wrote to its SSD today, the SSD wear, and
the apps that wrote the most. A line starting with `要報告` appears once, on
the first run of a day over the limit. Copy that line and the app lines below
it into the final report.

### ask と tracker 差分の送達記録

定時の `hourly_read.py` は未回答の ask と tracker の `new`・`gone` を `hourly-delivery.json` に保存する。送達を確認できない tracker 差分は次回に引き継ぐ。最新の差分が同じ項目に発生した場合はその差分を扱う。

1. `scripts/hourly_delivery.py --dir <今回の保存先>` で対象と送達状況を確認する。`--json` は送達の根拠となる記録 ID も表示する。集計の対象は指揮への引き継ぎと担当への送信。三浦さんへの提示と承認には既存の手順を使う。
2. 指揮に引き継ぐ項目は `scripts/handoff.py send --read-dir <今回の保存先> --body-file <引き継ぎ本文> --delivery <REF>` で追加する。複数の項目は `--delivery` を繰り返す。受信箱に記録された引き継ぎ本文と、既存の `send --ask` の回答送達記録を照合する。
3. 担当へ直接送る tracker 差分は `scripts/hourly_delivery.py --dir <今回の保存先> --message <REF>` で本文を生成し、既存の `send` で担当の作業場に送る。ボードの実行記録で宛先、本文、`turn_started` が一致した項目を送達済みとする。`input_accepted` のみは受理として表示する。
4. 最終報告に最新の「ask の送達記録」「tracker の送達記録」の集計を記載する。Stop hook はこの集計の件数を送達記録と照合して結果を保存する（太字・コロンなどの書式は問わない）。未確認の項目も報告できる。

Start the final report with the output of `customer_reply_queue.py render` (see 毎時の確認). `この回に回答案か確認待ちを作成` in the same summary names the requests to finish before that, those with a change after the request first.
The run saves `keys`, typed `rows` (kind, latest request, `request_id`, `request_at`, owner, recorded answer), and the persistent `queue` with `summary` in `customer-reply-candidates.json`. It includes Backlog Watch
`返信` and `担当確認` rows, tracker deadlines of today or earlier in Japan (`期限`), and unstarted (`未対応`) Backlog gaps assigned to me (`mine: 1`, `need: 対応`) with no workspace (`書いた workspace なし`) unless marked `ignored` by a `tracker:<KEY>` `放置` decision.
For `返信` rows whose `request_id` matches the previous run, `queue` carries over `first_seen_at`, valid `artifact`, `miura_answer`, `handoff`, and `previous_presentations` while requiring a fresh presentation record for the current run; a newer customer comment resets the item to `pending`.
When `triage-notify` supports `--reconsider-answer`, it checks the latest available customer reply queue
for questions addressed to Miura. A question about an already decided request is refused with the saved answer and its time.
A new customer request allows another question once the hourly read includes it. Use `--reconsider-answer`
to revisit the saved answer or to ask about a different point that mentions the same issue.
Before running reads, `hourly_read.py` checks `later_runs` and exits with code 3 when a later non-`skipped_precheck` scheduled run already started (pass `--force` to override).

The 15-minute stall check also reports new external Backlog comments on issues
written to by a worktree classified as blocked or waiting. When the comment is
newer than the lane's activity, the notification gives the issue key, time,
comment URL, and `send` command. The lead or hourly runner relays the comment.

When deploying deadline alerts, update the running orca-board collector and
let it refresh Backlog into the Board database. Install the matching Harness
release on the target Macs and update this skill through APM. Verify the
scheduled entry point above prints the issue key and deadline alert, including
the old and new deadline, editor, and time for a recent change.

Asana status and Backlog Watch compare with the most recent successful read of
their own command in the same directory history, ordered by command read time.
Backlog compares issue rows without elapsed wait times. New notifications
remain in the command's output. Asana skips comparisons when review
requests were only partially retrieved.

When another tab has explicitly been appointed lead, read the open requests in
the shared hourly state, then scan and review the rows. Run
`requests-needing-owner --from SCAN_JSON` and `stale-asks --from SCAN_JSON` as
described in `references/hourly-state.md` and include every `needs_owner`
request, each `closed_issues` request to close, and each `stale-asks` entry, in
the handoff to the lead on every run. A
lane's `done` leaves the user's request open until the lead verifies the
original symptom is gone. Then do only the
cleanup allowed before a user choice by the Boundary and `cleanup.md`. Write the
questions and instructions for other lanes, including any cleanup done, in one
file and send it with `~/.claude/skills/orca-session-triage/scripts/handoff.py
send --body-file FILE --since <the NEXT_OFFSET of the run's first inbox read>
--decision KEY (once per question)`
(`--kind info` with nothing to hand off but cleanup). At the moment it sends,
it adds every inbox report that arrived after the scan began and the lead's
latest message, unanswered question count, and undelivered queued instructions
with their enqueue times and elapsed minutes, read again from its transcript,
and under 「指揮が未読の ask」 each `unseen_asks` entry of `lead-state` below.
These facts go to `triage-notify --appendix-file`, so the ask checks read only
the body: a lane's reply draft quoted in the facts already passed its own send.
For an ask it runs `triage-notify --check-only` first and records the decision
keys only after that check passes, so a refused handoff is not counted.
`--decision-ask KEY=ID` binds a decision to its inbox ask (repeat per key).
The lead defaults to the shared state's appointed worktree; `--lead-worktree`
overrides it, and `--state-file` selects the shared state for both `send` and
`lead-state`. Both display timestamps in JST (+09:00).
`handoff.py lead-state` prints JSON with `worktree` (path),
`agents` (states and stop times), `final` (the lead's newest message of its
own and its time, also while a turn runs or after an API error such as a usage
limit ended it), `api_error` (that error's text, or null), `transcript` (the
current conversation's path, or null), `user_messages` (the user's ordinary
messages since the newest kept handoff, with `at` and `text`, excluding task
notifications), `pending_questions` (unanswered questions, choices, and ask times), `answered`
(questions answered since the newest kept handoff, with the choice and note per
question and ask and answer times), `rejected`
(questions closed without an answer since the newest kept handoff, with ask and
close times), `unseen_asks` (`id`, `ts`, `source`, `text`: open asks whose ID
prefix is absent from the lead's transcripts outside undelivered queued input.
While the watch runs, these are asks received before the last lead message.
A stopped watch also includes later arrivals), `queued_input`
(undelivered instructions and enqueue times), and
`terminals` (handles and `screen_tail`, an array of the screen's last lines,
not a string);
`--orca` selects its CLI.
`lead-state --summary` displays the watch status and last notification exit
recorded by the watcher, followed by one line per unanswered, answered, or
unseen question with its ID. When the watch has been stopped for more than 30
minutes since its last exit, a 要対応 line with the restart command comes first,
and `handoff.py send` puts the same line, with the count of unanswered asks, at
the top of the handoff.
`lead-state --grep WORD [--since HH:MM|ISO]` adds `matches`: timestamped lead
and user speech, AskUserQuestion calls, and text tool results containing the
literal word, ignoring case. `--since` applies to the search; `user_messages`
still starts at the newest handoff. HH:MM means its most recent occurrence in
local time. Search reads the current transcript.

The scan and lead-state treat a connection error as past when the rendered
Claude screen shows a later reply/tool call (⏺) and a running status line,
with no tab still ending at the error. The old notice may have scrolled off.
Then `api_error` is null and `final` comes from the screen, with an unknown
time (`at: null`). A usage limit also accepts a completed later turn.

Pending questions answered through shared hourly state or delivered answers in ask-answers carry
`answered_elsewhere` (the answer time) and `answer_source`. A call whose every
question is answered also carries the last answer time and `close_selector`
commands, listing every heading, for tabs showing the matching selector. Read
the answer evidence before running one; the command checks the screen again.
A partial batch has annotations only on its answered questions and no close
command. Administrative answered marks are not answer evidence. Identical
hourly question wording under different lanes or decisions stays unannotated;
inbox questions must also identify one ask uniquely. Reading lead-state never
closes a selector.
`--claude-projects` selects the transcript root for both commands.
Do not sign the body: it ends the
text with `<session name>（HH:MM の定時）`, the name ListAgents prints first and
the session's start time, and replaces a signature the body ends with. When it
says on stderr that it sent without one, the handoff went unsigned. Ack the
NEXT_OFFSET it prints: it is
past the run's own handoff entry, unless another report reached the inbox
first, which then stays unread for this run. Each handoff it sends is kept in
`~/.cache/orca-session-triage/handoffs/` with its kind, keys, and time;
`handoff.py last` prints the newest, so read the previous run's handoff with it
rather than from transcripts. `handoff.py search WORD [WORD...] [--since
ISO|HH:MM]` prints each kept handoff whose text or decision keys hold any word
(case ignored), with its time, kind, and file, then the matching lines and
keys: find whether an earlier run handed a line off with it, not by grepping
the JSON. The
lead asks the user and directs the lanes. End without
starting a watch or changing the workspace comment (`hourly_state.py comment`).
Include each 「レビューの番」 PR URL and its command, or the missing source to
confirm, in this run's handoff to the lead. Do not start its review in the
hourly tab while another lead is appointed. Hand each 「指摘対応担当」 PR to the
lead the same way, as a lane for the lead to start with `spawn-lane --topic`.
Name any Orca environment the scan could not reach in the handoff, and each
`hook errors` line of `scan_sessions.py --from SCAN_JSON --summary` (the Mac
and the hook file it could not find: that Mac's checks do not run). First check
on that Mac that the file is still missing: a tab that has not run since keeps
the old error on its screen. Review rows from the reachable Macs in the same
run.

The lead does not send terminal input to a scheduled tab, so its answers reach
later runs through `scripts/lead_decisions.py`. Give each question in the
handoff a stable key in the form `hourly_state.py asked --decision` uses, such
as `remove:ENVIRONMENT::PATH`. `handoff.py` refuses to send while any
`--decision` key already has an answer and prints those answers, and records
each key it sends. It also refuses, and prints what it found, while a report
from another tab of this workspace (a parallel scheduled run) or an answer to an
ask the body names reached the inbox or the answer records after `--since`,
while a worktree a `remove:` key names sent an ask or info after it, and while
the lead handed work after it (`send` or `spawn-lane`, read from the board's
event log, `--board-events`) to a worktree the body names or a `remove:` key
names, printing each send's time, target, and opening text: a close candidate
or verdict written before that work is stale. Fix the body from them, then
pass `--seen ID` (repeat per id: a report's, an answered ask's, or a send's id,
or their first 8 or more characters) for each one the body now reflects. A delivered answer whose recorded sender worktree and session
both match this run is labelled 「（この回の送信）」 and needs no `--seen`.
Answer records from `send` and `inbox_read.py answered` now include that source;
an older record or an unknown session keeps the usual check. It also refuses
while a later scheduled run began or was skipped for this run, as `read`
prints it. `--force` bypasses these freshness checks. Use `--seen` for events the body already reflects.
A recorded [no-handoff decision](hourly-state.md) still blocks a send that names its worktree.
Before writing the handoff, run `lead_decisions.py
unanswered` without arguments: it prints `{"unanswered": [...], "settled": [...]}`.
Each unanswered key includes `first_handed_off_at`, `handed_off_at`, and
`handoff_count`. Settled keys include the decision or bound ask's answer record;
old handoffs without an ask binding still read. For a
key naming PRs or issues (`merge:owner/repo#136`, `merge:owner/repo#12+#14`,
`spawn:owner/repo#6303::review-fix`, `spawn:owner/repo#159`) it adds each one's
`type` (`pr` or `issue`), `state`, `updatedAt`, and `updated_after_handoff`, read
with one GitHub query per repository, plus inbox reports naming the key, PR
reference, or URL, split before and after the last handoff. An issue also has
`worktrees`: the Orca worktrees linked to it or to a PR that closes it (`[]` for
none, null when Orca could not be read). `--asana-status OUT_JSON` adds each PR's current `asana` object from the
run's saved status output; without it, no Asana values are attached. A
repository gh cannot read leaves them null and is named on stderr. Carry each
key still open into this handoff. When its PR changed since (merged, closed,
or updated), check whether the question still stands: drop it, or ask under a
new key. Do not collect keys from earlier handoffs or read PRs one at a time.
Key a question about an Asana 99 value as
`asana:<item>:<owner/repo>#<number>`, item one of `complete`, `priority`,
`assignee`, `review-state`, `pr-state` (`asana:complete:example/app#12`):
until the key has an answer, `asana99_status.py` marks that difference
答え待ち and `asana_pr.py ensure` refuses to write it.
`lead_decisions.py show` gives the answers: follow each as
the lead's direction for its row, and name what you did in the handoff. When a
row's situation changes so the answer may no longer fit, ask under a new key.
`show --match WORD` (repeat per word) matches any word in the key or answer,
ignoring case, and prints one line per answer. A line cuts its answer at 160
characters and then says 「…（続きは --json）」: before acting on a cut answer,
read it whole with `--json`, which prints the matching records with their full
answer, key, time, and the line's marks. `--since-last-handoff` selects
answers since the newest saved handoff; `--handoffs-dir` selects that directory.
These views show newest answers first in JST and mark a `remove:` key 未実行
while its path still exists. `--history` adds the answers a later record of
the same key replaced, marked 置き換え済み (under `replaced` in the JSON): read
it when a key's latest record, such as 「中継済み」, does not say the answer.
The lead records an answer with
`lead_decisions.py record --decision KEY --answer-file FILE`, and several with
`lead_decisions.py record-many --file FILE` (or on standard input), one JSON
object per line: `{"decision": KEY, "answer": TEXT}`, adding `"decided_at"`
(ISO 8601 with its offset) for an earlier answer. An answer on an Asana 99
item also takes `"value"`, what it puts there (`record --value`): `true` or
`false` for `complete`, the Asana user gid for `assignee`, the option name for
the others. `asana99_status.py` shows a 「答えと違う」 row while Asana holds
another value; without `"value"` it cannot compare. Write `{answered_at}` in
the answer where its time goes: both commands replace it with the recorded
time in JST (`17:18`), as `hourly_state.py answered` does, and refuse an
answer that still holds another `{snake_case}` placeholder, naming it.
`record-many` checks every line first,
names each wrong one, and records nothing until all are right; do not call
`record` in a shell loop. When the lead relays the answer to a lane, it uses
`send --decision <answer> --key KEY` instead (repeat per key, with `--ask <id>`
for the ask it answers): the key and the ask are recorded answered once the
send lands. Records are only appended, and a later record for
a key replaces its earlier answer. `record` and `record-many` warn, and still
record, when a text that only says the answer was passed on (「中継済み（…）」)
replaces an answer.

When this run leads, read the shared hourly state before the scan. Match the
saved left rows to their newest final messages, retain pending questions, and
check promised handoffs and open requests. After the scan, run
`requests-needing-owner --from SCAN_JSON`, assign a live lane to each
`needs_owner` request or raise the needed decision, and close each
`closed_issues` request with `request-close`. Run `stale-asks --from
SCAN_JSON` and handle each entry as `references/hourly-state.md` says. Keep every other request open
until the lead observes that its recorded symptom is gone. Then:

- Run the `backlog-watch` skill and include new notices and issues awaiting your reply in the hourly report.
  Put each `渡し忘れ` row (相手に頼んだのに自分が担当: your reply asked someone to act and the issue
  is still yours) in the lead's handoff with its 渡す相手. Start no lane for it and write nothing to
  Backlog; the lead reassigns it when 渡す相手 names both the person and the status and no lane is
  still working on the issue, and lists the rest.
  When the section reads `相手に頼んだのに自分が担当 未確認`, backlog-watch could not read the rules:
  a `渡し忘れ` row that disappeared is unchecked, not resolved. Tell the lead so.
- Send each `topic check --all` drift row to a live agent of the workspace it
  names with `send`, quoting the row and the fix it prints. When another lead
  is appointed, put the rows in the handoff instead.
- Send the `tracker-gaps.json` rows in `gaps` to their `workspace` with `send` (on its
  `host`), one message per workspace quoting each row's `text` and `fix`. When
  another lead is appointed, put the rows in the handoff instead.
- For each `new` key of `ui-server-waits` (`画面の Issue <- サーバーの Issue・PR`), read both and decide
  whether the screen work waits on that open server item; a mere mention is no wait. For a wait, put the
  screen Issue, the server item, the reason, and the next date in the report, and tell the server item's
  lane with `send` (or the lead in the handoff) that a screen waits. Start a lane when the specification
  is settled and nobody owns the server item. For each `gone` key whose screen Issue is still open, check
  that the server change runs on devel and whether a comment there already says so. If none does, put a draft
  naming the fields or APIs the screen can use in the lead's handoff; the lead decides who posts it.
  `~/.claude/skills/orca-session-triage/scripts/ui_server_waits.py --owner OWNER` lists every current row.
- Every run, process the "次の一手" rows in asana99_status.py output with the
  asana-pr-review skill, even when its value differences were already judged.
  List 「レビューの番」 rows as PRs waiting for Miura. The shipping workflow
  owns the independent review before merge. When relaying findings, include
  the review status from the Asana sync. Keep
  「レビュー待ち」 until a person other than the PR author submits a review or posts
  a comment in the PR conversation or diff. The author's replies, independent
  or bot findings, and unsubmitted reviews leave that state in place. When the author has
  addressed all human findings and requested re-review, use 「指摘対応済み（未承認）」
  if the sync confirms it. For 「要確認」, read the review and comment bodies
  and check for outstanding findings before relaying the status.
  For 「指摘対応担当」, start the lane in this run with `spawn-lane --topic <PR URL>`.
- Record each new question as `references/hourly-state.md` says and ask with
  AskUserQuestion. Recording it sets the triage workspace's Orca comment to
  「要判断: …」 (「The triage workspace's comment」 there).
  Keep the tab with that unanswered question open. A later run works through
  other rows and never repeats the recorded question. Once answered, record
  the answer before directing a lane. Other rows' verdicts are acted on in
  every run, changed or not, so a finished or stalled row is handled again
  until it is closed; `cleanup.md` decides which removals need no question.
- Record each item the report lists for the user without an AskUserQuestion
  (a decision shown in its text, a wait carried from an earlier run) with
  `hourly_state.py presented`, so the next run reads it from `pending` and
  `stale-asks` as 提示済み・未回答 instead of from this run's transcript.
  Use the item's `stale-asks` `id` as the key, and for an `unasked` row
  (`row:<identity>`) its `since` too, so the next `stale-asks` shows the row
  once. Do not make a new key for a wait that already has one. When the lane
  has spoken again, record its `row:` key with the new last-message `since`:
  `presented` closes the earlier wait and keeps it under `replaced`.
- When nothing needs the user, end with one line and no question.
- Last, run `~/.claude/skills/orca-session-triage/scripts/hourly_state.py
  comment --result "<what the run did>"`, so the board shows the last run
  below the open questions.
- Leave no Monitor or other background job in this tab after the turn. A
  background job makes Orca report the tab as working and delays the next
  hourly run. Publishing an Artifact starts a live
  watch (its result says `Live subscription: arming`): stop it right after
  publishing with ArtifactComments `action: "watch"`, `on: false`, and the
  artifact's `url`. The Stop hook names a watch still running.

Check the external watch with
`~/.claude/skills/orca-session-triage/scripts/inbox_watch_service.py status`.
The Stop hook names a stopped service. Do not start a replacement Monitor in
the tab.

## Actions の未起動

GitHub Actions がジョブを起動しなかった理由は `gh api repos/O/R/check-runs/JOB_ID/annotations` で確認する。

組織の予算額と、上限に達した際に停止するかは
`gh api 'organizations/ORG/settings/billing/budgets?per_page=100&page=1'` で確認する。
`has_next_page` が `true` の間は `page` を進める。`budget_scope` が `organization` で、
`budget_product_skus` に `actions` を含む予算を確認する。単数形の `budget_product_sku` で返る場合は
値が `actions` の予算を確認する。
当月の純利用額は `gh api 'organizations/ORG/settings/billing/usage?year=Y&month=M'` の
`usageItems` から Actions の `netAmount` を集計する。Billing API へのアクセス権限は組織ごとに確認する。

## Permission and trust prompts

When a lane waits for permission to run a tool or asks whether to trust a
folder or hook, report the worktree, terminal handle, and prompt to the
operator. Leave the prompt open for the operator to answer in that terminal.
Check the lane again before retrying any pending delivery.

## External inbox service and cutover

`scripts/inbox_watch_service.py render` prints the launchd user agent for
review. It runs the existing `~/.local/share/eotel-harness/current/bin/watch-inbox` with the
existing `~/.cache/orca-briefs/offsets/close-done-triage.offset`, restarts it
after exits, and appends its output to `~/.cache/orca-briefs/triage-watch.log`.
The generated service pins the local `python3` and `orca` paths so launchd can
run the watch and its Orca Task reconciliation without a login shell.
The inbox itself remains the source for hourly reads. Only one process may read
this offset at a time.

After the PR is merged and this skill is installed, get approval for this
cutover before changing the live watch:

1. Have the lead handle the reports already in the inbox. Then run
   `~/.claude/skills/orca-session-triage/scripts/inbox_read.py initialize`
   once while the old Monitor is still running. The new reader starts at that
   byte position; later arrivals are retained.
2. Ask the lead to stop the old `watch-inbox` Monitor in its tab and end its
   turn. Do not send terminal input to that tab. New inbox lines remain in the
   inbox while the watch is stopped.
3. Run `~/.claude/skills/orca-session-triage/scripts/inbox_watch_service.py activate`.
   It refuses to start if any process still reads the existing offset. Do not
   reset or copy the offset.
4. Run the same script with `status`, inspect `triage-watch.log`, and use
   `inbox_read.py read` to check delivery. The lead tab remains free of
   Monitors. Check the next scheduled run's new tab before claiming delivery works.

The ask alert service has its own cursor and shows a Mac notification with the
lane name and first line of each new `ask`. It alerts even while the lead tab is
active: tab-state checks can race with a new report, and the notification does
not acknowledge or answer it. The main watch and hourly reader keep their own
cursors. After this change is merged and installed, run
`~/.claude/skills/orca-session-triage/scripts/inbox_watch_service.py activate-alerts`
once, then `status-alerts` and inspect `~/.cache/orca-briefs/triage-alert.log`.
Activation starts at the current complete inbox line; later arrivals are
notified. Existing reports remain available to the hourly reader.
The same service saves new `done` reports in its cleanup queue and checks
them six minutes after the report timestamp. It retries connection failures and
retains the queue across service restarts. It verifies the sender tab and merged PR, then
uses the checks in [Closing worktrees](cleanup.md). The worker logs its result
to `triage-alert.log` while ask notifications continue. Restart the existing
alert service after updating the skill so it loads the worker:
`launchctl kickstart -k "gui/$(id -u)/com.eotel.orca-session-triage.alert"`.

With terminal-notifier 3.x (nix-config installs it through zerobrew), pressing
the notification runs `orca terminal switch` for the sender's agent tab, adding
`--environment` when the ask came from a paired Mac. Without it, or when the tab
is gone, the notification only shows the ask. Activation resolves `gh` and adds
its directory to the service PATH for the merged-PR checks. The PATH also includes
`orca`, `terminal-notifier`, and `/usr/local/bin` (for `docker`). After installing
terminal-notifier or updating the service PATH, run
`launchctl bootout gui/$(id -u)/com.eotel.orca-session-triage.alert`, remove
`~/Library/LaunchAgents/com.eotel.orca-session-triage.alert.plist`, and run
`activate-alerts` again. On a Mac where `terminal-notifier -diagnose` reports
that permission was never requested, run
`open -a /opt/zerobrew/opt/terminal-notifier/terminal-notifier.app --args -message test`
once and allow notifications; a request from a terminal tab is refused.

## 毎時の確認

1. `inbox_read.py open-asks --json`、`inbox_read.py open-asks --undelivered`、
   `lead_decisions.py unanswered`、`hourly_state.py pending` を実行する。
   未配信の回答は指揮に引き継ぐ。指揮の最新の質問と未処理の
   引き継ぎも照合する。受信箱の既読位置にかかわらず確認する。
2. `backlog-watch` を毎回一度実行し、「こちらの番」「相手に頼んだのに自分が担当」「返信後も自分が担当」を
   Backlog の最新コメント、担当、関連 PR と作業場に照らす。Orca と GitHub
   の状況を確認し、`asana-pr-review` で Asana「99 PRレビュー」の
   未完了タスクを GitHub の状態と同期する。レビュー依頼、merge 後の
   残存指摘、承認済みの未 merge を確認する。
3. 運用担当者へ未提示、提示済み・未回答、回答後も次の作業が停滞している
   依頼を確認する。最新の回答、決定、実際の着手で解消した項目を除き、
   元の質問 ID、決定キー、依頼 ID を再利用する。
4. 定時の報告には、三浦さんの回答が必要な項目だけを `render` の冒頭の節に記載する。
   `waiting-list.md` のほかの項目は件数と一覧のパスを記載し、担当か指揮に引き継ぐ。
   「解消の候補」は根拠を確認し、解消済みなら一覧の `close_command` で閉じる。
   報告の最後に、`cloud-lane share` の 1 行（その日に始めた担当のクラウドと手元の件数）を記載する。
   「予約の復旧確認」では予定していた処理の実行履歴を確認し、未実行なら復旧の要否を報告する。
   保存済みの結果から再生成するには
   `scripts/hourly_state.py waiting-list --from stale-asks.json --out waiting-list.md` を使う。
   受信箱の回答や取り下げは解消の候補として確認する。未提示の項目を先にし、
   課題リンク、停滞内容、最終更新と経過時間、必要な回答または次の作業、
   担当を記載する。長い一覧は5件ずつに分ける。提示済みの項目は一覧に残し、
   新しく判断が必要な項目だけ推奨と理由を添えて質問する。
5. 同じ一覧と対応内容を `triage-notify --kind info` で指揮へ通知し、
   回答の原文と日時を記録して担当へ渡す。下書きの依頼と投稿の許可は個別に
   確認する。Backlog への投稿や担当変更、merge、本番反映には個別の許可を使う。

顧客の最新依頼ごとに、依頼に対応する Backlog の返信コメントを確認する。
未返信の依頼は、同じ回で最新のコメントと実装の状況を読み、回答案を作成して三浦さんに伺う。次の回や指揮に先送りしない。指揮や担当に引き継いだ依頼は、返信するまで「未対応」に数える。

サーバーの対応が devel に反映された時点で、結果の返信案を作成して伺う。本番の反映を待たない。本文には「開発環境に反映しました」と事実どおりに記載し、本番に反映したとは記載しない。

`hourly_read.py` は、依頼と `backlog-watch` にある GitHub の Issue・PR から、依頼後に既定の branch へ merge された PR と、担当が devel への反映を報告した記録を `customer-reply-inputs/<KEY>.json` の `implementation.landings` に保存する。merge は devel への反映を意味しないため、担当の報告と配備の状況を確認して次のどれかを記録する。
- devel に反映済み: 回答案（`record --draft-file`）と伺い
- 未反映または一部だけ反映: 確認待ちに `--devel-status '未反映: <根拠>'` または `'一部反映: <残り>'` を指定
- 反映後に三浦さんが保留と回答: 確認待ちに `--devel-status '返信保留: <回答の原文>'` を指定
- 依頼と無関係の報告: `record` に `--dismiss-landing <報告の ID> <理由>` を指定（ID は案内と報告に表示する先頭 8 文字でもよい。同じ依頼では次の回から表示しない）

本番への反映を記載する回答案は `--production-evidence <確認した記録>` が無ければ保存できない。三浦さんの「返信しろ」という回答は回答案の作成の指示として扱い、作成した回答案を伺う。
`hourly_read.py` は定時の回で課題キー、コメント ID と日時を Backlog と照合し、依頼、履歴、担当、関連 PR の状態、宛先の所属を `customer-reply-inputs/` に保存する。資料を求める依頼には、同じ課題に依頼後に担当者または開発側が添付した資料を確認してから Codex で返信案を生成する。それ以外は定型の確認待ちをキューに記録する。定型の確認待ちは未処理として扱い、三浦さんの回答が無い限り、読んで判断した回答案か具体的な理由に置き換えるまで Stop hook が終了を止める。担当が記録した確認待ちは、依頼と実装の状況が同じ間は次の回に引き継ぐ。

`customer-reply-generation.json` に入力のダイジェスト、検査結果、失敗・繰越の理由を記録する。入力が同じ検査済み成果物は再利用する。Codex の起動は 1 回の定時につき最大 2 件、1 件 45 秒まで。返信案は課題キー、依頼 ID、日時、入力にある添付の事実、敬称と所属、日本語の検査を通過したものだけキューに記録する。資料が依頼に対応するか、その内容を相手に共有してよいかは承認時に確認する。

最終報告は `~/.claude/skills/orca-session-triage/scripts/customer_reply_queue.py render --file <PATH>` の出力で始め、出力をそのまま記載する。走査や片付けの結果はその後に記載する。出力は「三浦さんの伺いが要る件」（回答案と、受信箱にある三浦さんあての未回答の ask）、「顧客への未返信」（引き継ぎ・確認待ち・期限）、件数だけの行（除外済み・担当の整理）の順になる。各課題には、キューの成果物（回答案、確認待ちの理由・次の担当・途中報告案）、`human_check`、`failed` または `deferred` の課題の `reason` を含む。Stop hook は報告の先頭と件数の行も照合する。Stop hook は課題キーごとの欄に保存文と同じ文字列があるかを照合する。出力の行は要約や言い換えで変更せず、補足は行を残して追記する。`retained` は手動の返信案を保持した状態を示す。自動生成した返信案は最新の入力で検査が完了したものを提示する。前回の検査済み案は、同じ入力に戻った場合の再利用に備えて保持する。依頼と実装の状況を保存できた課題は、生成が失敗・繰越になっても定時の担当が回答案か確認待ちを記録する。保存できなかった課題だけ、Stop hook が理由を照合してその回の報告を許可する。生成記録ファイルを保存できない場合は、キューの各項目の `generation` を参照する。投稿は `backlog-post` の既存の個別承認を使う。報告必須の課題は `--require-report` と `--prepare-report` で確認を作成する。確認の作成後に三浦さんがボードを使わず定時のタブか指揮のタブで投稿を許可した場合は、同じ作業場から `inbox record-direct-approval <確認 ID> --uuid <発言の UUID>`（または `--quote <発言の全文>`）で記録する。許可の発言より前に、返信の全文を発言で提示しておく。

提示後に `~/.claude/skills/orca-session-triage/scripts/customer_reply_queue.py` で提示記録を保存する。担当者が確認済みの成果物を記録する手順も同じコマンドを使う。
- 回答案の記録: `~/.claude/skills/orca-session-triage/scripts/customer_reply_queue.py record --file <PATH> --key <KEY> --draft-file <FILE>`（または `--draft`）
- 確認待ちの記録: `~/.claude/skills/orca-session-triage/scripts/customer_reply_queue.py record --file <PATH> --key <KEY> --waiting-reason <理由> --next-owner <次の担当> --interim-report-file <FILE>`（または `--interim-report`）
- 提示記録: `~/.claude/skills/orca-session-triage/scripts/customer_reply_queue.py present --file <PATH> --key <KEY> --channel ask_user_question|report|board_ask|backlog_prepare_report [--ref <ID>]`（`record` に `--present-channel` を添えて同時に記録することもできる。成果物を後から差し替えた場合は再提示が必須で、`--channel report` は最終報告本文に回答案または確認待ち 3 項目の記載があることを照合する）
  - 三浦さんの判断待ちではボードに ask を登録し、`--channel board_ask --ref <ask ID>` で保存する。AskUserQuestion で提示した場合は `--channel ask_user_question` を指定する。担当名に `三浦` または `miura`（大文字小文字を区別しない）が含まれる場合にこの条件を適用する。
- 三浦さんの回答の記録: `~/.claude/skills/orca-session-triage/scripts/customer_reply_queue.py answer --file <PATH> --key <KEY> --text <回答の原文> --answered-at <三浦さんが回答した時刻、ISO 8601> [--executor <実行する担当>]`（または `--text-file`）
  - 三浦さんが定時のタブで回答したら、その回のうちに記録する。回答は顧客の新しい依頼を受信するまで次の回へ引き継がれ、`render` は「三浦さんの回答（決定済み・実行待ち）」と表示する。`answer` は、確認待ちの次の担当を `--executor` の担当に変更する。`--executor` が無く三浦さんの判断待ちだった確認待ちは、次の担当を指揮に変更する。次の担当を変更した場合は提示記録を取り消すので、続けて `present` で提示を記録する。次の回の自動の確認待ちも、同じ担当を次の担当にする。回答済みの依頼は「次の担当: 三浦さん」の確認待ちでは保存できない。回答の時刻が顧客の依頼より前の場合は保存を拒否する。
  - 次の担当が指揮（`指揮` または `triage-lead`）の確認待ちと、`--executor` の無い回答済みの依頼では、`record` か `present` に `--lead-ask <指揮あての ask の ID>` または `--lane <起動した担当の作業場名>` を指定する。指定が無い保存は拒否される。info での伝達と、三浦さんあての ask（`waits_on` が三浦さんだけ）は記録にならない。`--lane` には作業場のパスの末尾（`<lane>` または `<repo>/<lane>`）を指定する。Orca の表示名は照合しない。
- 最終報告の欄の出力: `~/.claude/skills/orca-session-triage/scripts/customer_reply_queue.py render --file <PATH>`（最終報告の冒頭を、Stop hook が照合する形式の Markdown で出力する）
- 進行確認: `~/.claude/skills/orca-session-triage/scripts/customer_reply_queue.py check --file <PATH> [--report-file <REPORT.md>]`（未処理や `backlog-watch` 取得失敗が残れば終了コード 1。`--lead-ask` の ask が受信箱に無いか取り下げ済みの場合と、`--lane` の作業場が Orca に無い場合も未処理になる。`--channel report` の提示は `--report-file` または Stop hook で課題キーごとの記載範囲に成果物があることを照合するまで未確認になる）
実際の返信コメントか、その依頼に対する運用担当者の明示的な除外
（「こちらで返信する」「返信不要」など）を確認するまで、同じ判断依頼 ID を
毎回掲載する。既読、担当設定、下書き、指揮への引き継ぎ、将来の期限、
依存タスクや本番確認の待機中も掲載する。新たな顧客依頼は別途判定する。

Stop hook は同じ定時の回の `customer-reply-candidates.json` を照合する。成果物の提示記録、生成を繰り越す理由、未対応の課題キー、報告の順序のうち、最終報告に必要な記載が欠けていれば終了を止める。
運用担当者が除外を決めた場合は、決定キー `customer-reply-exclude:backlog:課題キー::comment-<ID>`
（コメント ID 不明時は `customer-reply-exclude:backlog:課題キー`）に `除外: 理由` を記録する。
キー単独の除外は最新依頼の時刻より後（分精度の依頼時刻は次の分以降、依頼時刻が不明な場合は当該回の開始以降）に記録した判断に適用する。
キューの全件と最終報告を確認して通過した回は `<state_dir>/<session_id>/customer-reply-passed` に記録し、
同じ read に対する後続の発言や後続の turn では再照合しない。
後の定時の回が既読位置を所有している場合は照合せず、後続回の注意を通知して終了を許可する。

指揮がいる場合は、判断や担当への指示をまとめて `triage-notify --kind ask --waits-on 指揮`
で引き継ぐ。ask と tracker 差分を引き継ぐ場合は `handoff.py send --delivery` を使用する。
`handoff.py send` は、本文が「連絡済」への変更を求める課題の担当者の役割を backlog-watch の `handoff_status.py` で照合する。開発者の番の課題と、役割か状態を確認できない課題が残っていれば送信しない。

引き継ぎ本文の PR を GitHub の URL または `owner/repo#番号` で指定すると、`handoff.py send` は PR の更新より新しい指揮の回答を時刻と ask ID とともに標準エラーに表示する。回答者の作業場から指揮の回答であることを確かめる。リポジトリを特定できた回答には記録コマンドを表示する。Asana 項目、回答で指定された値、回答ファイルを指定して記録する。番号だけの回答は候補として表示する。この照合で送信は中断しない。
`handoff.py lead-state` で指揮の未回答の質問、未配信の入力、
API エラーを確認し、指揮が停止中なら定時のタブから担当へ直接送信できる。
その場合は同じ内容を `triage-notify --kind info` で指揮に通知する。
例外として、`handoff.py send` は引き継ぎに `backlog-watch` の「返信」行で「担当へ未送達」の印がある課題を含み、その作業場に担当のタブがある場合は、指揮が稼働中でも社外コメントの URL を直接送信して本文へ「担当へ送達（HH:MM）」と記載する（タブが無い場合や送信失敗時はその課題だけを `triage-notify --kind ask --waits-on 指揮` で送る）。
受信箱は定時用カーソルで参照する。定時タブの入力通知はタブ外の watch サービスを使う。

## The automation

Keep the existing automation in its current workspace. To set providers and
models independently, choose a local roles file and set `ORCA_TRIAGE_ROLES`
to its absolute path. Each role accepts the existing workspace path or Orca
workspace ID and its Orca `agentId` and `model`. An omitted lead uses the
existing `hourly_state.py appoint-lead` setting. An omitted hourly provider or
model uses the existing automation's selection.

```json
{
  "lead": {"workspace": "/workspaces/triage-lead", "agentId": "codex"},
  "hourly": {"workspace": "/workspaces/triage-hourly", "agentId": "claude"}
}
```

Use model IDs from Orca's launch choices. Include `"model"` in either or both
roles when choosing a specific model. Run these scripts by path from the
installed skill:

- `scripts/handoff.py lead-command` prints the lead's Orca launch command.
  Use it when starting a new lead with the configured choices. For a Codex
  lead receiving Harness inbox notifications, launch in an Orca terminal
  with `--surface terminal` so the notifier can verify the input receipt.
- `scripts/hourly_runs.py --automation-command` prints an `orca automations
  edit` command with the existing ID, shared hourly prompt and installed
  precheck. Without an hourly workspace in the roles file, pass `--workspace`.
  Review the generated prompt against `hourly_runs.py --prompt` before
  executing the edit. Keep any workspace-specific instructions you still need.
- Orca runs the precheck through `/bin/sh` with the login `PATH` in the repo's
  main checkout. The generated command passes the actual existing workspace.
  The precheck skips a working scheduled turn or one with a background job.
  A tab whose turn failed and has not changed for 60 minutes does not hold the
  next run. When the same tab skips three runs in a row, `inbox_alert.py` asks
  the lead once, with the tab's handle, conversation name and last update.
  A waiting question may remain open across runs. A manual automation run
  bypasses the precheck.
- `scripts/hourly_runs.py --tail --questions` lists scheduled runs, precheck
  skips, pane, provider transcript, last utterance and each question's
  received answer. Missing or unreadable transcripts are reported per run.
  `--prompt` and
  `--set-prompt FILE` use the existing automation. Keep the
  `orca-session-triage hourly` prefix so the run and cursor tools can find it.
  The Claude prompt starts with a slash to activate the skill command.

### Asking from Codex

Set `ORCA_TRIAGE_ROLES` for the lead and hourly script invocations. Use
`inbox_read.py questions --provider codex` to build the Codex async input
batch. Claim the selected `items[].id` with `inbox_read.py claim` in the
current role's workspace before asking. Pass the supplied titles and
options to Codex's native input tool. For the synchronous tool use the
corresponding `items[].id` as the tool question ID and keep the same
`[ask <id>:<n>]` suffix in its question text. A question for an unstructured
ask uses `[ask <id>]`.
Recheck the claim and original question while preparing a follow-up.

Run `inbox_read.py open-asks` after input. It reconciles formal Codex input
for questions claimed by the configured workspace. It records each confirmed
answer under the original ask ID and number. A missing, skipped or unreceived
answer keeps its question open. Relay confirmed answers through the existing
`send --ask <id>:<n>` path. In the hourly Claude tab, use the existing AskUserQuestion
and hook workflow. The lead uses Orca Board.
