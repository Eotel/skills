# Assigning work and relaying decisions

## Assignment brief

This check precedes every new assignment and additional work instruction,
whether starting a new worker or sending to an existing lane. Read the issue,
the user's instructions and, for a follow-up, the lane's latest output. The
brief must identify the target, expected result, scope, and evidence of
completion. A clear request can go straight to the ordinary brief.

For a behavior change, specify the operation, expected result, environment,
real or mock integration and required evidence before dispatch. In
`spawn-lane --contract`, list the expected results in `acceptance_criteria`
and the steps and artifacts in `required_evidence` (both arrays of strings).
Include the same details in follow-ups via `send`. For the pilot, include the
project verifier's plan from the release bound to the run.

For a mockup built from a provided design draft (design ZIP or Figma URL),
include these acceptance criteria in the brief:
- Reuse the provided draft's components, copy, colors, typography, and spacing;
  change only the elements named in the request.
- Attach a diff table (element, source file and token/variable, change, and
  reason) and a side-by-side comparison image with the original design draft.

For a fix, require reproduction before edits and the same operation afterward.
Even with one worker, the lead independently repeats the operation, compares
the observed result with the expected one and checks the commit, contract
revision, environment and artifact hashes. If replay is unavailable, record
the reason as unverified. Keep these results separate from merge approval.

Have the worker resolve reversible choices from issue decisions, ADRs, repository
rules or prior answers and report the choice with its source. Ask when these
leave a decision open or conflict. Keep required approvals for irreversible
actions, external posts (each separately), policy, costs and permissions.
Silence is not approval.

If plausible interpretations differ on the target, result, or completion
and would change the work, the lead must apply one of these skills before
sending anything:

- `reframe` when the problem or terminology points to different work.
- `sharpen` when the problem is identified and the approach, deliverable,
  or verification remains unclear.

For this check the user has authorized both explicit-only skills. Open the
chosen `SKILL.md` in `~/.agents/skills/reframe/` or `~/.agents/skills/sharpen/`
and apply it to the source material in the lead's turn. Use the resulting
rewrite to make the brief concrete while retaining the user's scope and
constraints. Ask only for a decision the evidence cannot resolve. Until the
brief is concrete, stop before any send or start, including `send` and
`spawn-lane`. Resolve the ambiguity as lead before assigning the work.

## Batching questions and sending answers

- Before showing Miura a file for business users, check it against the current
  acceptance criteria for those files.
- Before showing Miura a mockup built from a provided design draft (ZIP or
  Figma), verify its diff table and side-by-side comparison image against the
  original draft and send it back to the lane if it introduces unrequested
  changes.
- Quote each `waiting` session's question from its transcript; Codex request
  titles and options come from the rollout. A request marked
  `answered_in_chat_later` was usually answered by a later user message: confirm
  before listing it. Put a recommended option first.
- An inbox `ask` sent with `triage-notify --questions` carries its questions in
  AskUserQuestion's shape. `scripts/inbox_read.py questions` prints the next
  four as AskUserQuestion input (`questions`: the question's `context`, one
  sentence on what the work is and what choosing does, and for a production
  write its `impact`, what users' screens, reports, and imports see after the
  write, before it, the issue named after it, and the recommended option first
  and marked; `read --id` also shows the context and impact before the
  question) with each one's `id`, `source`,
  and `handle` in `items` for relaying the answer. Relay each answer with
  `send --decision <answer> --ask <id>`: the question drops out of the next
  batch once the send lands. A question a later ask of the same lane withdrew
  is refused with that ask's id; answer the newer one. `--after <next_after>` pages on without recording
  anything. The questions come from the asks not answered yet (`open-asks`),
  wherever the inbox cursor stands. A question another tab claimed with
  `inbox_read.py claim` (it is asking the user now) is left out and listed
  under `claimed`; claim the ones you ask before asking them.
- Before asking a decision that a verdict or final message leaves open, search
  that lane's user messages and, in an hourly run, the shared questions and
  answers in `hourly-state.md`. A final
  message that offers to change course ("if you decide otherwise, I will fix
  the PR") reports a decision already made: ask only the step still open, such
  as the merge.
- Read each row's `done_cards` with its final message. What is left for the
  user (a decision, an approval, a login or check only they can do, a request
  they cut short) is a question in this pass, quoting what is left. A card with
  nothing left for them closes without a question (`cleanup.md`).
- An `open_pr_cleanup` row can still carry a historical transcript question.
  Relay that question as usual; `cleanup.md` removes the checkout without a
  separate close/keep question once its safety check clears.
- Offer `finished` worktrees that `cleanup.md` does not remove without asking,
  and `unstarted` worktrees, in the same pass as close/keep choices. Include
  each `stalled` row's next step (`next-step.md`) and each kept
  worktree's `closable` shells as one close/keep choice per worktree. An
  `unstarted` agent's task reuses its repository's established request form,
  found in that repository's earlier transcripts (for example
  `$ship <issue URL>`).
- Before asking the user about a Backlog ticket or posting to it, run
  `~/.local/share/eotel-harness/current/bin/ticket-activity <KEY>` and drop the questions and
  posts another tab already settled. On 2026-10-19 the triage asked about two
  tickets and drafted a reply on a third that a lead tab in another workspace
  had already settled.
- Questions go stale within minutes. Right before sending, re-read each target
  session's latest message and composer and drop answers that no longer apply.
- Before relaying a lane's question to the user, write one concrete example: who
  uses which screen, does what, and what happens. If the lane's question cannot
  support that example, return it to the lane for a clearer question before
  asking the user.
- A null `handle` on a done card can mean its tab is asleep or no live tab can
  be assigned to it uniquely. Check the worktree's agent terminals and
  transcript first.
  Use a live terminal only when it clearly belongs to that session. If no tab
  of that agent type is live, reopen the same session in its worktree using the
  transcript's session ID and the resume command in `cleanup.md`, then ask it
  to rewrite the question. If tab ownership remains ambiguous or the session
  cannot be reopened, report a blocked next step with the reason; keep the
  unclear question out of the user's decision list.
- Send each answer with
  `~/.local/share/eotel-harness/current/bin/send <handle> "<answer>"`. Add
  `--ask <id>` for an inbox ask's answer, and give `--file <path>` in place of
  the text for several lines. send checks the input box for unsent text before
  sending, matches the delivery afterwards, and prints `sent:`, `queued:`,
  `LIMITED:`, or `FAILED:`. A busy Codex shows `queued:` until its next tool
  call; report that instead of resending. `LIMITED:` (exit 3) means the text
  landed but the agent stopped at its usage limit and works again only after
  the reset; report the reset instead of resending.
- A pending AskUserQuestion in Claude Code is a selector ("Enter to select ·
  ↑/↓ to navigate"), not a prompt. Move the cursor with
  `orca terminal send --terminal <handle> --text $'\e[B' --json` (↓; `\e[A` is
  ↑), read the screen to confirm the highlighted option, then send a bare
  `--enter`. The transcript then records the chosen answer.
- Before passing an unnamed screenshot or question to a lane, find where it
  comes from: search its fixed text in the candidate repositories and read the
  other triage tabs' latest output. If the source is still unclear, ask the user
  which system it is.
- When a meeting or a review gives feedback on a case's work, write its
  feedback record first, in `~/.cache/orca-briefs/<case>/`: the transcript as
  said, links to the pages or PRs made from it, and the fixes as `- [F1] …`
  lines (form: `~/.local/share/eotel-harness/current/bin/feedback_record.py --help`). A
  scratchpad is deleted with its session. When the case has an implementation
  lane, hand the record over in the same pass: `send <worktree> --feedback
  <record>` to a running lane, `spawn-lane … --feedback <record>` to a new one.
  The lane's `triage-notify --kind done` is then refused until it answers every
  item. On 2026-11-05 a lead put a meeting's feedback on a page, kept the
  transcript in a scratchpad, and sent nothing; the lane did not change, and
  another session read the meeting again and proposed a layout the page had
  already ruled out.
- Before writing a brief or an AGENTS.md for a lane, read `codex-prompting`,
  `agentic-docs`, and `writing-for-agents`; before running several lanes in one
  repository, read `worker-contract`.
