# Upstream

This is an Eotel-maintained copy of [mizchi/skills/ast-grep-practice](https://github.com/mizchi/skills/tree/62f580819410cb1d398e4d7f234bbd0aad1c1a15/ast-grep-practice), imported at `62f580819410cb1d398e4d7f234bbd0aad1c1a15`.

License basis: [repository license declaration](https://github.com/mizchi/skills/blob/62f580819410cb1d398e4d7f234bbd0aad1c1a15/README.md#license). The skill directory contains no separate LICENSE.txt; the declaration defaults such skills to MIT. The copyright and MIT permission notice are retained in [LICENSE.txt](LICENSE.txt).

The entrypoint routes to the imported workflow under references. Eotel additions cover deterministic pipe reproduction (diagnosing-bugs) and the Node --import lint preset (ast-grep-practice).

Eotel corrected CLI output and severity options, CI snapshot guidance, and the Go and lodash examples against the installed ast-grep CLI. These corrections are maintained in this copy.

The AST and CST inspection commands are documented in [the practice workflow](references/practice.md#looking-up-kind-names). The test reference focuses on fixtures and snapshots and omits the upstream test-result legend.

Tool provisioning is performed outside unfamiliar repositories so repo-controlled registry configuration cannot select the tool binary.
