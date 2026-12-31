# Eotel Skills

Write each skill description in one or two sentences. Name the action it
performs and the situation that triggers it.

Keep the skill root short. Give readers the decision they need, the condition
for consulting a reference or script, and the outcome to verify. Put recipes
and environment details in the referenced material. Require approval only at
destructive, production, or external boundaries.

Verify model IDs, CLI flags, and SDK details against current primary sources.
For Codex instruction design, consult
`codex-prompting/references/prompt-design.md`.

Use the Python standard library for skill scripts. Exercise real Git behavior
in temporary directories and mock external CLIs at the boundary. Document
commands by their executable path.

After a new skill merges, add its directory to the distribution manifest for
each target that needs it. See the [installation guidance](README.md#install).
