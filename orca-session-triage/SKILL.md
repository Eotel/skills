---
name: orca-session-triage
description: Sweep Orca agent sessions, relay batched answers and next steps, clear the board's done cards, and close finished tabs and worktrees. Use when the user asks which Orca sessions are finished, stalled, or waiting on them, wants their pending questions answered in one pass, wants done cards, finished sessions, tabs, or worktrees closed, or wants the sweep scheduled.
hooks:
  PreToolUse:
    - matcher: Bash
      hooks:
        - type: command
          command: 'f="$HOME/.claude/skills/orca-session-triage/scripts/bash_timeout.py"; [ -x "$f" ] && "$f" || true'
  PostToolUse:
    - matcher: AskUserQuestion
      hooks:
        - type: command
          command: 'f="$HOME/.claude/skills/orca-session-triage/scripts/stop_check.py"; [ -x "$f" ] && "$f" || true'
  Stop:
    - hooks:
        - type: command
          command: 'f="$HOME/.claude/skills/orca-session-triage/scripts/stop_check.py"; [ -x "$f" ] && "$f" || true'
---

# Orca Session Triage

Find Orca worktrees whose agents finished, stalled, wait on a human, or never
got a task; relay the user's answers and next steps in one batch; clear the
board's done cards; close what the user approves.

For lane-tab answers and duplicate-question checks, see [references/hourly.md](references/hourly.md).
Before assigning new work or sending additional instructions to a lane, apply
**Assignment brief** in [references/delivery.md](references/delivery.md).

## Where

- `scripts/scan_sessions.py`: classifies every worktree from Orca state plus
  Claude and Codex transcripts, lists the tabs it could close (`closable`), and
  gives each `stalled`, `unsure`, and `waiting` row its `git` and `pr` state.
  It reads GitHub with one GraphQL query per repository, and reads a PR's
  reviews and comments again only after its `updatedAt` moves (kept per PR in
  `--pr-cache`, `~/.cache/orca-session-triage/pr-activity/`).
  `open_pr_cleanup` marks a checkout with no current agent, no local changes,
  and HEAD at its open PR head for removal without asking, unless its Orca
  comment contains 「消さない」 or 「残す」, or its HEAD commit or review-pr log is
  under thirty minutes old (reason 「別の担当が使用中（時刻）」); a historical
  transcript's question still gets its usual class and must be relayed.
  It reads the paired Orca environments listed by this Mac. A remote row
  carries `environment` and uses Orca's last agent message when its transcript
  is unavailable locally. When Orca keeps no message of the worktree's agents
  there, the scan reads its tabs' screens: Claude Code's reply bullet (⏺), turn-end line
  (`✻ … for …`), or mode line (⏵⏵) names an agent the terminal list leaves
  out (it does on some reads), and the last ⏺ reply, or the indented lines
  above the turn-end line when the ⏺ scrolled off, is the row's
  `orca_message` (`from: screen`). Codex's reply bullet (•, not a command it
  ran) or turn-end line (`Worked for … • HH:MM`) names Codex the same way; its
  last reply, or the `↳ Recap:` under that turn's end when the reply scrolled
  off, is the message. A local Codex tab with no recent rollout is read the
  same way (its tab is read even while Orca shows it working): a reply under
  its turn-end line is the row's `orca_message` (`from: screen`, `at` from
  the line's `• HH:MM` on the day of the tab's last output; the newest such
  reply across the worktree's Codex tabs). A tab that redraws on a later day
  moves that day, so when the lane sent a `done` or `info` within five minutes
  before the clock time on an earlier day, `at` is that report's `ts`
  (`screen_at` keeps the screen's reading, `at_from` names the report). Jev and the review queue read it instead of
  calling the row `unstarted`; it is the row's final message also over an
  older Claude transcript (a lane Codex took over).
  A Claude tab whose screen ends on the status line of a running turn
  (`· Composing… (17m 47s · …`, with no turn-end line or ⏺ below it) makes the
  row `working` (`screen_progress`, reason 「the tab's screen shows Claude
  working: …」) before Jev or a saved verdict. A usage limit that ended the
  transcript is past when a Claude tab shows a ⏺ after the limit's notice
  (worded as `USAGE_LIMIT` knows or as the start of the transcript's limit
  error), or after one that scrolled off, and then a turn-end or running status
  line, and no Claude tab shows the notice as its last word: the screen's
  reply becomes the final message and the row gets no `stop` (a lane resumed
  in another account writes its transcript elsewhere).
  A connection error is past under the same screen check when a ⏺ after its
  notice (or after it scrolled off) is followed by a running status line.
  `handoff.py lead-state` uses the same evidence to clear `api_error`.
  It also reads the tabs of worktrees with a done or waiting agent, the agent
  tabs of worktrees Orca keeps no agent for, and another Mac's shell tabs Orca
  lists without output: a permission selector or an AskUserQuestion selector
  (`Enter to select`) makes the row `waiting` with `prompt_waiting` (`tab`,
  `question`, `choices`, for a permission prompt `target`: the tool and
  its description, the command's first line, and a PreToolUse hook's reason,
  and `asked_at` when the transcript has the pending call it waits on)
  whatever verdict was saved, and its question, followed by the target, is the
  row's `question`; a notice that a restart dropped background jobs adds a reason,
  and such a shell ending at a bare prompt is `closable` (`references/cleanup.md`).
  A local row also reads the transcript of each Claude session running under
  it (its `sessions/<pid>.json`, matched first by the process's or an ancestor's
  `ORCA_TERMINAL_HANDLE` naming one of the worktree's tabs, else by the first of
  the process and its ancestors whose cwd is inside the worktree and not in a
  checkout nested in it, such as a worktree under its `.claude/worktrees`), even
  when the session started or moved its cwd elsewhere; among those it takes the
  transcript with the newest entry. Every Claude account's projects directory
  (`~/.claude/projects` and each Orca profile's) is searched, and of a session
  with a copy in several accounts the newest copy is read.
  A live Claude whose tab is absent also exposes `claude_sessions`: `pid`,
  `ORCA_TERMINAL_HANDLE`, `status`, and `waitingFor` from its process and session
  record, in `--row` and `--rows`.
  It also reads the worktree's processes by `rm_check.py`'s rule whose job a
  `sleep` or a shell running a command line or script started (a wait loop, a
  timed wait, an agent's background job; not an MCP server, or a dev server or
  plugin left behind). Each lists its running time, CPU time, and TCP peers
  whose connection closed in `processes`. A job stopped once every process at
  its ends lost its connection or added no CPU time for an hour (CPU times kept
  in `~/.cache/orca-session-triage/process-cpu.json`; a `sleep` never stops).
  One not stopped keeps a `stalled` or `finished` row `working` (reason 「a
  background job runs in the worktree: PID …」), unless an API error ended the
  turn or the lead has unread worker reports. A row working for a background
  job gives its processes in its reason, and is `stalled` once they stopped
  (reason 「裏の作業が止まっている: …」).
  Remote `git.dirty`, `git.unpushed`, and
  `pr.head_matches` are unknown until checked on that host. A failed remote
  connection is reported on stderr while the other hosts still scan.
  Local `git.unpushed` counts commits absent from every remote-tracking ref.
  `git.unpushed_content: 0` means HEAD has the same tree as `origin/main`.
  A tab whose output or screen shows a hook Claude Code could not run for a
  missing file (`hook error … No such file or directory`) puts it in the row's
  `hook_errors` (`host`, `path`, `tab`) and reasons, on any Mac. The screen
  keeps an old error until the tab runs again.
  `--summary` prints class counts (the class `--rows --class` keeps, the
  scan's count beside it as `(scan: N)` where they differ), review rows, finished worktree/tab counts,
  open PR cleanup rows, read-only checks for finished and open PR cleanup rows, and hook errors with their hosts.
  `--rows` prints one line per row (name, the
  verdict's class over the scan's, GitHub repo and PR, tab count, newest final
  message time, its question, `waits_on`, `next_step`, or message start,
  `reasons`, `git.dirty`, and `git.unpushed`); `--class CLASS` keeps one class.
  An open inbox ask or an unanswered hourly presentation keeps a row out
  of removal candidates and changes a finished row to waiting. The row lists
  the ask ID or decision key in its reasons, and removal views print it on stderr.
  `--row NAME` prints one row as JSON with the fixed keys its `--help` lists: no null strings, the
  newest final message of Claude, Codex, or Orca in `final` (a done card Orca
  recorded after it with other text takes its place as `source` `card`, and the
  row's final time in `--rows` and `--sort final` follows it), its `done_cards`
  with whole `prompt` and `last_message`, `github` as
  owner/repo from origin for `gh -R`, the agents' `transcripts` (`--transcripts`
  prints them as `claude <path>` or `codex <path>` lines. Add `--json` for
  Claude and Codex arrays of objects with `path` and `mtime`, a UTC ISO 8601
  timestamp or null when the file is unavailable. With no transcripts, stderr
  describes where the scan looked), `question_sources` (the
  lane's ask and info behind a question known only from its Orca comment's
  summary, as in `references/hourly-state.md`), and the PR's
  completed independent review (`review`: head, verdict, path, and whether it
  asks for changes on the current head) beside `merge_question`. NAME is
  repo/name as `--summary` prints it, the name (a unique one on another Mac
  needs no `ENVIRONMENT::`), the path, or the row identity; with no single
  match it lists candidates on stderr, each with the value that selects it and,
  when several match, its environment and repo, and exits 1. A path Orca lists
  under two repos (a linked worktree also registered as a repo) is one row
  whose `other_repos` names the other ones, and repo/name selects it under
  either. `--from SCAN_JSON` reads a saved scan
  instead of scanning again; `--rm-specs` with it prints `<path> <PR|->` for
  `rm-check-batch`: this Mac's open PR cleanup rows and finished rows without
  meaningful tabs (`--summary` gives another Mac's rows as `rm-check-batch --host`
  commands). A saved `finished` verdict without `needs_user` makes its agent
  tabs closable. Saved `blocked` and `waiting` verdicts keep their agent tabs.
  Removal views report the appointed lead, structured sessions, local
  directories whose `.git` is missing (not a worktree) or cannot be checked, a
  current owner decision, open asks and requests, and active holds on stderr.
  Active holds make the row `blocked` and name the release condition and
  follow-up. `--rm-specs --row NAME` (repeatable) prints only the named rows,
  a finished one also while its tabs remain. An explicit removal approval in
  `removal_decision` also permits a check; retain or defer answers keep the row.
  An answer recorded with `--after pr-merged:<PR URL>` permits it once that PR
  merged. One with cleanup values (`--discard`, `--compose-down`, `--archive-path`)
  or explicit `--approve` permits a check at once (`references/cleanup.md`).
  Only the row's own `remove:` keys decide it; a newer answer to one of their
  `::` sub-keys (`remove:local::PATH::db-down`) is shown as its `newest`
  (`decision`, `answer`, `decided_at`), and `--summary` adds it after the answer.
  `rm-check-batch --from` checks the same decision in a preview and before removal,
  closes approved idle tabs through `close_tabs.py`, and keeps all process and
  post-scan activity checks. A row it leaves out is named on
  stderr with why (another Mac's with its `rm-check-batch --host` command), and
  the exit status is 1. `--only NAME` scans one worktree and queues it in `--review-out` even
  when it would not need a careful read. Read rows through these rather than parsing the
  scan's JSON by hand. Jev
  (TypeSafe; key from `TYPESAFE_API_KEY` or `~/.config/typesafe/api_key`)
  reads each idle worktree's newest final message and returns `jev`: `asks`,
  the probability that it waits on the user (0.7 or more is `waiting`), and
  `status` (`in_progress`, `blocked_on_others`, or `done`) with its
  `confidence`. Only `done` can finish from Jev's verdict; the other two keep the row `stalled`
  with a reason, unless the row waited on someone else and its own PR merged
  after that message (`PR merged after the final message`). When `asks` is 0.3 to 0.7, `confidence` is below 0.6, or Jev
  gave no usable answer, the row is `unsure`. Jev's read is a fast first pass:
  the review queue below gets every row it judged a careful read. Orca also reports an agent as working while its background
  shell, monitor, or helper runs after its turn. Jev reads that row too: a
  question makes it `waiting` or `unsure`; otherwise it stays `working` with
  that reason, and never finishes while the job runs. A decision marker
  outlives its answer, so a `waiting` row's question is checked against its
  latest message before you ask it; when that message settled it, rewrite the
  comment without the marker so other tabs stop listing it. The marker alone
  leaves a row whose agent is in its turn `working` (reason 「old decision marker
  in comment」). A `waiting` row's `question`, in `--row`, `--rows`, and
  stale-asks alike, is a prompt on its screen, else the comment's text after the
  marker, the Codex reply read on another Mac's screen, the verdict's question,
  or the final message. Each row lists its
  `done_cards`, one per agent Orca shows
  as done: the `handle` that closes its tab (null while the tab sleeps or
  no live tab can be assigned to it uniquely),
  whether the user `interrupted` it, the `prompt` it last got, Orca's copy
  of its last message, the last lines of its tab's screen (`screen_tail`), and
  Orca's `draft` (whether it holds one) and its first 60 characters (`draft_text`), and
  whether the screen's input line is empty (`composer_empty`); null when the
  screen was not read. `--cards` prints each done card (its draft's first 60
  characters), `closable` tab, and `meaningful_tabs` entry on its own line,
  led by the worktree's name, a card or meaningful tab with a handle followed
  by its `read: orca terminal read --terminal HANDLE` command: read cards
  through it. `--cards --row NAME` (repeatable) prints only the named rows. With
  `--from`, a row with `closable` tabs ends with the `close_tabs.py` command
  that closes them. Finished and open PR cleanup rows include the local `rm_check.py` or
  `rm-check-batch` check from `references/cleanup.md`. Each row records the scan's start (`scanned_at`).
  The board keeps a card in Done until its tab closes.
  `unread` says the user has not opened the worktree since it last spoke. A
  repository's main checkout is a row (`main`) while it hosts an agent. A
  Claude or Codex turn an API error cut off, and a lead whose
  workers' reports, questions, or escalations sit unread since its last turn
  began (`unread_mail`, from Orca's orchestration mailbox), are `stalled` with
  that reason; the mail reason is also added to a `waiting` row. The API error
  wins even while Orca shows the agent working. A visible Codex command approval
  or clipped approval takes precedence over older Codex errors. The row's `stop` says
  which: a lost connection (`connection`, wake it), a usage limit
  (`usage_limit`, with the time it `resets`), an expired login (`login`, a
  person logs in), a full context window (`context_limit`, a new lane with a
  smaller scope), or another error waking would repeat (`other`, such as a
  safeguard flag; a person reads it). `--from SCAN_JSON --wake` prints each
  such row with its agent's tab and what it needs. A Codex screen ending in
  `■ Conversation interrupted` with no later activity is `stalled` with
  `stop.kind: interrupted` and the stop time. Stall watch signals the lead
  once the interruption passes its idle grace period. Confirm that the
  original instruction still stands before resuming an interrupted turn.
  For multiple local Claude
  tabs, it matches the stopped transcript's session record to the live
  process's `ORCA_TERMINAL_HANDLE`. A usage-limit row shows the latest
  `wake:<row>::*` answer and time when that answer says 「起こさない」.
- **Review queue**: `scripts/hourly_read.py` writes
  `~/.cache/orca-session-triage/reads/<run>/review-queue.json` and prints its path,
  row count, and classification command. For a separate scan, use `--review-out`
  in that run's directory.
  When every GitHub query or every Jev call failed to connect, the scan prints
  only a line starting with 「ネットワーク断」, writes no queue, and exits 3:
  scan again once the connection is back. It queues every row Jev judged from a final message (`unsure`, `stalled`,
  `waiting`) and every `stalled` row whose own PR merged, unless a careful read
  already classed that same final message. Then invoke the `orca-row-classify`
  skill with the directory printed by `hourly_read.py` (or the parent of the
  separate scan's `--review-out`): it reads the
  queue in a fresh Sonnet context and writes `review-result.json` there. Act on
  its verdicts, not on Jev's class: `waiting` is a question (`question`,
  `needs_user`), `blocked` is reported with `waits_on`, `in_progress` wakes the
  lane with `next_step`, `done_unmerged` is a review-or-merge choice, and
  `finished` goes to `cleanup.md`. Both the next scan and `--from` read matching
  queues and results in `reads/<run>/` and session directories. The next scan keeps each verdict in
  `~/.cache/orca-session-triage/verdicts.json` and shows it as the row's
  `verdict` until its final message, PR, latest review or comment from a person other than
  the PR author, tree, permission prompt, Orca comment, newest `done` or `ask` in the
  triage inbox or that ask's answer, or newest `info` sent after the lane's last
  instruction changes (a reply read from another Mac's
  screen has no time, so its text stands for it), or until every issue and PR
  its `waits_on` names closed (reason 「everything the saved verdict waits on
  closed: …」; read in the same GraphQL query: `repo#N` is the row's own
  repository, else the only one so named among this Mac's checkouts (by GitHub
  origin), else the only one of the row's organization ending in `-repo`; a name
  these rules do not settle, such as one two organizations hold or one checked
  out only on another Mac, is not looked up, so write `owner/repo#N`; and a
  bare `#N` the one named before it or the row's own), or until the adoption
  ledger has every proposal its `waits_on` or `next_step` names (full ID or the
  8-character prefix) adopted, rejected, held, or applied, a proposal handed to
  the row's own lane counting only once applied (reason
  「待っていた案が台帳で決まった: …」; the row is read again once, and a new
  verdict naming the same proposals holds);
  act on it the same way in every run. Each queued row carries those inbox
  reports and which report came last, since the Orca comment has no time; an
  answered ask carries `answered` (`at`, `note`) from `ask-answers.jsonl`. A Stop
  hook keeps the turn open while a queued row has no verdict.
  Codex ignores the fork, the model, and the hook: there, follow
  `orca-row-classify` in this session with that directory.
- `scripts/rm_check.py`: preflight before closing a worktree. Its verdict beats
  an agent's own "done" or "uncommitted". `--confirm-gone` confirms a removal
  finished. Both scanning and removal retain workspaces an Orca automation
  references with `workspaceMode: existing`, including disabled automations,
  and name the automation in the reason. In a finished local automation
  workspace, only verified idle tabs of completed scheduled runs can be
  `closable` (see `references/cleanup.md`).
- `scripts/close_tabs.py --from SCAN_JSON HANDLE ...` (or `--row NAME`, repeatable, for a
  row's `closable`, `meaningful_tabs`, and done-card handles): closes tabs the saved
  scan listed, and keeps each one whose worktree's transcripts, triage inbox
  reports, or agent states in Orca, other than the calling session's own,
  changed after the scan started, and each shell whose screen no longer ends at
  a bare prompt. Close tabs through it.
  `scripts/scan_sessions.py --from SCAN_JSON --close-finished` runs it for
  every finished row's `closable` tabs and names each tab such a row keeps;
  `hourly_read.py` starts it as a separate process after publishing the hourly
  report (`references/cleanup.md`).
- `scripts/stall_watch.py run`: judges the newest saved scan, with this Mac's
  transcripts, rollouts, and background jobs read again, by seven fixed rules
  (its `--help`): a wait loop
  outliving the PR it names, an answer recorded but never sent to the lane, a
  time the lane promised that passed with nothing keeping it, a verdict's
  outside wait that now holds, a turn an API error ended, a lane left idle
  after its last report, and a lane calling tools for 90 minutes with no
  report, commit, push, PR, or word from anyone. A PreToolUse hook that keeps
  failing to run goes out as its own `ask` naming its lanes. New signals reach the lead as one `ask` from
  `stall-watch`; each is kept in `~/.cache/orca-session-triage/work-checks.json`
  and, when the board offers `orca_board_commitments.py check`, in its
  work_check table, and is never sent to the lead twice. One the board did not
  take goes to the board again on later runs while it stands and nobody closed
  its ask. A stopped lane's signal names its
  recovery by cause, and a work recovered twice gets replanning instead
  (`references/next-step.md`, Recovering a stopped lane). The lead recovers
  the lane as the signal says (`send … --ask <id>` or `spawn-lane`) or closes
  or keeps the signal (`inbox_read.py answered <id> --note …`). `stopped-at PATH…` prints when an
  agent last did anything, as `lanes-idle` measures it.
- `scripts/timeline.py --since TIME [--until TIME] [--lane WORKSPACE] [--match TEXT] [--json]`:
  one timeline of what the lead and the lanes did (time, who to whom, what happened, a
  summary, the record's id), merged from the triage inbox, ask answers, the lead's
  decisions, the board's log of `send`, `spawn-lane`, and `backlog-post`, holds, undelivered
  sends, the adoption ledger, and the comments, PRs, and merges this Mac's Claude and Codex
  transcripts finished. Read a lane's line before cancelling or changing an instruction it
  already has, and search it (`--match`) for a fact a lane reported. Its `--help` names each
  record; Orca sits behind its `SessionHost`.
- `references/delivery.md`: batching questions, sending answers, giving
  lanes work, and handing them meeting or review feedback.
- `references/next-step.md`: what each `stalled` worktree needs next.
- `references/answer-page.md`: one page for many answers.
- `references/cleanup.md`: closing worktrees, tabs, and done cards.
- `references/hourly.md`: a run started as `/orca-session-triage hourly`,
  setting up the Orca automation that starts it, or ending a turn of the
  session the automation runs in.
- `references/retro.md`: submit an evidenced proposal during work, review
  historical evidence, run the daily review started as
  `/orca-session-triage retro-review`, or reconcile legacy decisions.

## Done

Every row in this run's review queue has a verdict, every agent worktree has
a class you checked (the verdict, where it has one) and none is left `unsure`, the
user saw every live question and every `stalled` row's proposed next step, each
sent answer or step reached `turn_started` or is reported as queued, every done
card is closed, asked about, or reported with the reason it stays, each
approved or left-behind worktree is gone from `orca worktree ps` and from disk,
and each approved tab is gone from `orca terminal list`.
When another tab has explicitly been appointed lead, completion is the scan,
permitted cleanup, and any handoff in `references/hourly.md`.

## Boundary

- Scanning, reading transcripts, and `rm_check.py` are read-only: run them
  without asking. The scan sends each idle worktree's newest final message
  (its last 4,000 characters) to TypeSafe's API; without a key it sends
  nothing.
- Removing worktrees, branches, containers, or volumes, closing tabs, merging
  or requesting review, and giving an unstarted agent a task need the user's
  choice per item. These exceptions act first and report after:
  - A finished worktree with no meaningful tab (including one with no agent tab,
    a `done` report or 「完了」 comment, no uncommitted or unpushed changes, and
    no open hold or ask) that `rm_check.py --archive-scratch` clears is removed.
  - A worktree with a merged or closed PR is removed, including when its class
    is `unsure`, after the checks in [Closing worktrees](references/cleanup.md)
    clear the checkout and its tabs on the owning Mac.
  - 「agent がいなくて、手元の内容が PR と同じ（未 push・未変更が無い）作業場は、PR が Open でも聞かずに消す。」
  - A done card that leaves the user nothing to do has its tab closed.
  - A previous scheduled-run tab that `references/hourly.md` verifies as
    finished, idle, and free of unanswered questions is closed at the next run.
  - A row stalled by a lost connection or by unread worker mail gets one line
    that wakes it to continue its own work; a row stopped by a usage limit gets
    it once the reset time has passed, and an expired login or another API
    error is reported.
  - A lane a full context window stopped goes to a new lane with the rest of
    its work, and one whose tool calls keep failing to a lane of the other
    agent (`references/next-step.md`, Recovering a stopped lane); a work
    recovered twice is replanned instead, and each is reported.
  - A task the user approved as the follow-up of another lane's result ("when
    A settles it, give B the task") goes to B once A reports it.
- When a lane waits for a permission or trust decision, report the prompt to
  the operator who can answer it in the lane's terminal (see `references/hourly.md`).
- Relay answers verbatim; the session answers the user's follow-up questions.
- In an hourly run, the automation's session directs the lanes unless another
  tab was explicitly appointed lead; `references/hourly.md` bounds the other
  tab's work and explains the external inbox service.

## Observed triage facts

Read [references/observed-triage-facts.md](references/observed-triage-facts.md) when troubleshooting a tool used in hourly triage.
