# Choosing a remedy

Locate the first decision that diverged from the expected behavior. Compare
what happened with a similar run that succeeded, and identify what a person
had to supply. Separate confirmed facts, hypotheses and open questions, and
cite where the evidence can be checked. If a rule already covers the case, verify whether the worker
received and consulted it, whether its wording determines the expected
behavior, and whether its check actually ran. Repair the gap the evidence
identifies before adding a rule.

| Gap | Where to fix it |
| --- | --- |
| Unclear goal or outcome | Specification and acceptance criteria |
| Missing rationale or inconsistent terminology | ADR and glossary |
| Missing procedure | Skill |
| Error that can be detected mechanically | Types, lint, or tests |
| Check that did not run | Hook or required CI check |
| Check that could be bypassed | Permissions or repository rules |
| Anomaly visible only during execution | Logs or monitoring |
| Unclear responsibility | Approval and stop conditions |

Keep approvals, value judgments, exceptions and hard-to-reverse actions
under human control, even when people intervene frequently.

Use work reports as observations and ledger proposals as candidates for a
change. Favor proposals backed by recurrence or substantial impact, relevance
to other work, and a reproducible way to measure the outcome. Address serious
problems promptly even if they are rare. A proposal becomes an operational rule
when it is adopted and implemented.

When adopting a change, define a metric and comparable successful cases. Compare
before and after for recurrence of the original failure, regressions in normal
cases, and unnecessary blocks outside the intended scope. If the change is
ineffective, revisit the explanation for the failure before strengthening the
rule. Narrow its scope if the original case improves while surrounding cases
regress. Mark sparse evidence as inconclusive. Route removal and weaker checks
through the existing human review, and preserve the removal decision and reason
in the ledger.
