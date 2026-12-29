# Next step for a stalled worktree

A `stalled` row has nothing running and nothing asked, yet its worktree is
open: it waits on the user as surely as a question does. Give every one a
proposed next step in the same pass as the questions.

Read the row's `git`, `pr`, Orca comment, and latest message, then propose:

| State | Next step |
|---|---|
| Reason "turn ended with an API error" | wake it now: send the lane one line saying its last turn was cut off and to continue from where it stopped; report it after |
| Reason "usage limit; resets …" | wait: send that line once the reset time has passed; until then report when it resets |
| Reason "context window full" | recover it in a new lane with a smaller scope (Recovering a stopped lane below); report it after |
| Reason "login expired" | report it: a person runs `/login` in that tab; do not send it work |
| Reason "turn ended with an API error waking does not fix" | report the error: a person reads it (a safeguard flag, an invalid request) and decides; do not wake it |
| Reason "N orchestration messages unread since its last turn began" | wake it now: send the lead one line naming the unread reports and `orca orchestration check --run <run>`; report it after. On a `waiting` row, ask the question as usual and send the wake line too |
| Reason "final message says work continues, yet no agent runs" | read its screen: a helper, background job, or CI still running means it is working, so leave it; otherwise the lane continues or says where it stopped |
| Reason 「裏の作業が止まっている」 | wake it now: send the lane one line naming the PID and command, saying the job has added no CPU time for an hour or lost its connection, and asking it to check and restart or end it; report it after |
| Reason "final message waits on someone else" | blocker: name who it waits on, no question |
| Reason "no agent session in this worktree" | 「agent がいなくて、手元の内容が PR と同じ（未 push・未変更が無い）作業場は、PR が Open でも聞かずに消す。」 Use `open_pr_cleanup: true` and `cleanup.md` without asking unless the Orca comment contains 「消さない」 or 「残す」. `rm_check.py` holds those rows until the lead answers `remove:<path>`. HEAD matching the PR head proves the push even when local remote-tracking refs are stale. On a remote row, check the same facts on its host. Otherwise report its PR state and ask before removal |
| Reason "final message says done" | the work is done but not merged or closed: the rows below pick the step |
| `git` is null | the checkout is missing or unreadable: look at the path first |
| `pr.head_matches` is false | the PR found is not this checkout's HEAD (a reused branch name): confirm the PR before using its state |
| `git.dirty` or `git.unpushed` above 0 | the lane commits and pushes, or discards. An exact PR head match already proves HEAD was pushed to that PR, even when local remote-tracking refs are stale. |
| No PR, commits beyond the base | the lane opens a PR |
| Open PR with `pr.reply_after_last_commit` true | the lane reads the new human review, PR comment, or line comment and responds; `waits_on: self` names the next actor |
| `pr.review` is `APPROVED` and checks pass | merge |
| No review requested and none given | request a review, or merge |
| Review requested, none given yet | blocker: waiting on that reviewer, no question |
| `CHANGES_REQUESTED`, or review comments not yet answered | the lane addresses the review |
| PR merged, or nothing left to do | close the worktree (`cleanup.md`) |

- Repository practice decides who reviews and who merges; the user picks the
  step. Before offering, check the author's recent merged PRs
  (`gh pr list -R <repo> --state merged --author <login> --json mergedBy,latestReviews`)
  and the repository's agent memory.
- Open items written in the Orca comment or the latest message ("要確認",
  "残り", "未確認") are questions: list them with the row.
- GitHub's PR API gives the last commit's time, not a guaranteed push time.
  `reply_after_last_commit` is a prompt to read the activity, especially if a
  commit was prepared before it was pushed. On a remote row, use `--environment
  <row.environment>` for Orca commands and inspect its checkout there before
  deciding whether it has local changes or unpushed commits.
- When one row waits on another's merge or deploy, say which row unblocks which
  and order the steps that way.
- Send the chosen step to the row's lane as one line, as with answers, so the
  lane carries the CI and deploy follow-ups. Run it yourself only when the lane
  is gone.
- Keep the board truthful: `orca worktree set --worktree path:<path>
  --workspace-status in-review` while a reviewer is the blocker, `completed`
  once the work is done.

## Recovering a stopped lane

For `stop.kind: interrupted`, check whether the original instruction still
stands before sending a continuation. Stall Watch suppresses the signal once
it sees a newer Codex turn or a send to the interrupted tab.

Recover a lane that stopped mid-work by what stopped it. `stall_watch.py`
names the step in each signal's 「立て直し」:

| Cause | Recovery |
|---|---|
| Lost connection (stop kind `connection`) | the same work continues: one line to go on from where it stopped. `connection_wake.py` sends it once the connection is back; send it yourself when the signal still comes |
| Full context window (`context_limit`) | a smaller scope in a new lane: `spawn-lane` a brief with only the rest of the work (what is done, what remains, its branch or PR), then stop the old lane's tab |
| Tool error (`busy_without_progress` with half or more of the run's tool calls failed) | a different model, once its screen shows the same tool failing again and again (a test run failing while the lane fixes code is not one): `spawn-lane` the same work with the other agent (Codex for a Claude lane, Claude for a Codex lane), then stop the old lane |

After a new lane takes the work, close the signal with
`inbox_read.py answered <id> --note "立て直し: <old worktree> → <new worktree>"`
(one pair per lane the ask named; a bare name is in the old work's repository
and on its Mac, else write it as the ask does, `<environment>::repo/name`):
the new lane then carries the work's recoveries.
| No error (`idle_after_report`, or `busy_without_progress` whose calls succeed) | Read the screen. For `idle_after_report`, check the Backlog status in the alert and verify any unknown status before deciding whether to resume, close or wait. |

A work recovered twice is not recovered a third time. When its signal says
「…に立て直した。3 回目はせず、この作業を外して計画を立て直す」, take the work out
of the lane (stop its tab and say why in its Orca comment), replan around it
(split it, change the approach, or leave it for later), and report the new
plan. A recovery is an earlier `api_error_turn`, `idle_after_report`, or
`busy_without_progress` signal of the same work (repo/name) in
`work-checks.json` whose ask you answered with a send (`send … --ask <id>`)
that reached its lane within a minute, or closed as handed to a new lane as
above. A signal closed as waiting is none, even when an answer reached the
lane meanwhile, so wake a lane for a signal through `--ask`. A connection wake with no signal is not
counted: a lost connection stops every lane at once and says nothing about
the work.
