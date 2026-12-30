# Eotel Skills

Reusable agent skills packaged for APM. Each skill keeps selection metadata in a
short description, shared workflow decisions in `SKILL.md`, and conditional
detail in references or scripts.

## Install

Declare the skill directories in your project's APM manifest. See the
[manifest schema](apm-usage/references/manifest-schema.md) for package selection
and [deployment checks](apm-usage/references/deployment-verification.md) for
verifying the installed files. Install only the directories needed by the target
workflow. The Codex orchestration callers also require
`codex-orchestration-core`.

Before withdrawing `exec-plan-migration` from a shared installation, follow its
[retirement and distribution gates](exec-plan-migration/references/lifecycle.md).

## Authoring

See [`AGENTS.md`](AGENTS.md) for authoring decisions. Run
`python3 -m unittest discover -s tests` for the offline checks. When editing
skill metadata, use the installed skill-creator's `scripts/quick_validate.py`
with PyYAML. It reports Claude Code extension keys as unexpected; the accepted
extensions are listed in `tests/test_skill_frontmatter.py`.

| Change | Edit | Verify |
| --- | --- | --- |
| Japanese wording checks | [Scanner](natural-japanese/scripts/check_japanese.py), [writing rules](natural-japanese/SKILL.md) and [revision guidance](yomiyasu/SKILL.md) | Check the [tool comparison](docs/research/2026-10-09-natural-japanese.md) for limitations. Run `python3 -m unittest discover -s tests -p test_natural_japanese_scripts.py` for the writing checks. |
| Plan validation | [Plan checker](agentic-docs/scripts/check_plans.py) | Run `python3 -m unittest discover -s tests -p test_check_plans.py`. The [instruction study](docs/research/skills-text-audit-1208/README.md) describes what its scores can establish. |

## Python checks

Python files are checked with Ruff's `ANN` and `PTH` rules and with ty. Run the
same checks as CI with `.githooks/pre-commit` after installing `uv`.

Install the reviewed hook into Git's directory for each worktree, then enable
that copy. A later branch checkout cannot change the installed hook:

```sh
hook_dir="$(git rev-parse --absolute-git-dir)/python-hooks"
mkdir -p "$hook_dir"
cp .githooks/pre-commit "$hook_dir/pre-commit"
chmod +x "$hook_dir/pre-commit"
git config extensions.worktreeConfig true
git config --worktree core.hooksPath "$hook_dir"
```

Ruff ANN/PTH and ty check every Python file without file-specific exceptions.
The documented PTH115 exception preserves raw symlink targets.
The two PTH100 exceptions in `yomiyasu` preserve lexical drive-relative path
resolution on older Windows Python versions without following symlinks.

## Skills

- `adoption-triage`: classify retrospective improvements, record review items, and read adoption decisions.
- `agentic-docs`: create or reorganize agent-readable repository documentation.
- `apm-usage`: operate APM manifests, packages, targets, and lockfiles.
- `ast-grep-practice`: create structural lint rules and use the shared Node import guard.
  Eotel maintains the MIT-licensed copy from mizchi/skills.
- `business-logic-extraction`: move framework-neutral business decisions into
  named domain units.
- `class-sweep`: find sibling occurrences of a plausibly repeated defect class.
- `claude-cloud-dispatch`: send a self-contained task to a Claude Code cloud
  session (`claude --cloud`), prepare a repository's cloud environment, and
  bring the session's PR back reviewed.
- `devenv-init`: scaffold supported devenv.sh project environments.
- `diagnosing-bugs`: reproduce and repair hard bugs and performance regressions.
  Eotel maintains the MIT-licensed copy from mattpocock/skills.
- `data-model-review`: keep, drop, or reshape data models on evidence, and check that a PR records why.
- `django`: refactor Django ORM/query boundaries and DRF-owned policies.
- `go`: use `$go ISSUE-URL` in Codex or `/go ISSUE-URL` in Claude Code to
  assign work from triage-lead. Add any limits after the URL.
- `markdown-lint-setup`: configure remark and textlint for repository Markdown.
- `natural-japanese`: write and revise human-facing Japanese in the reader's terms;
  flag expressions for contextual review with a Python scanner.
- `yomiyasu`: revise AI-written Japanese while preserving meaning and facts.
  This copy is the MIT-licensed `nanaism/yomiyasu` v3.0.0 skill
  (`skills/yomiyasu` at tag `v3.0.0`, commit `7b212ff2f037953b8c233ae315e5c08e7fc36da6`),
  unchanged except that the `.codex-plugin/plugin.json` metadata is omitted
  because APM 0.35.0 treats it as a native Codex plugin and refuses the shared
  `agent-skills` target. `yomiyasu_check.py` stores copies of the original and
  final text in `.yomiyasu/` by default, with private file permissions and a
  local `.gitignore`.
- `orca-session-triage`: sweep Orca agent sessions for finished or stalled
  worktrees, waiting questions, and agents that never got a task; batch the
  answers and next steps, clear the done cards, and close the finished tabs
  and worktrees.
- `orca-row-classify`: class the rows of an `orca-session-triage` review queue
  in a fresh Sonnet context (invoked by `orca-session-triage`, not directly).
- `join-lane`: make the agent of a worktree opened in Orca (Cmd+N) the triage
  lead's lane, from a first instruction, issue or PR URLs, a brief file, or the
  issue Orca links to the worktree.
- `plan-exec`: create and execute durable repo-local implementation plans.
- `exec-plan-migration` (temporary): move a repository from the legacy
  `completed/` plan archive to forward-only plans. Requires `plan-exec` and
  `agentic-docs`. Remove it once the remaining repositories have migrated.
- `pr`: write a PR body in the template the repository calls for (its own, the
  review-first template for repositories of the account and its organizations, or the
  upstream template elsewhere) and check its headings.
- `real-browser-verify`: verify changed UI behavior in an authenticated browser,
  or in a macOS desktop app built around a web view, driven behind the user's windows.
- `repo-local-git-hooks`: repair repository hooks bypassed by global Git config.
- `review-response`: handle reviews that came back on many PRs and drive each PR
  to its end state. Uses `codex-orchestration-core` for implementation work.
- `ship`: carry a change through implementation, PR, CI, and review resolution.

### Codex prompts and orchestration

- `codex-prompting`: write a task prompt, system/developer prompt, `AGENTS.md`
  instruction, or custom-agent definition.
- `codex-orchestration-core`: shared safety and acceptance contracts for the two
  orchestration workflows below.
- `codex-orchestrator-brief`: create a repository-backed implementation spec and
  multi-wave handoff prompt for another agent to run.
- `codex-tdd-orchestration`: run live multi-agent Codex implementation with
  isolated ownership, TDD, cold review, and integration gates.
- `worker-contract`: define file ownership and reporting for concurrent writers.
