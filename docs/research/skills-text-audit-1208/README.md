# Instruction ablation on the plan checker

| Condition | Replicate scores (out of 10) | Median |
| --- | --- | --- |
| A — full | 9, 9, 9 | 9 |
| B — domain only | 9, 9, 9 | 9 |
| C — minimal root | 9, 9, 9 | 9 |

All nine patches scored near the ceiling. This task could not distinguish
the effect of providing instructions from the effect of withholding them.
On this task the additional instructions did
not meet the registered threshold. The minimal condition is sufficient for
the observed scores. One task cannot establish the value of a distribution
package for other work.

## Reproduce the comparison

Use baseline `ea0105f6c85f6b4025689e84f1460eec10f79c5d`. The task was to repair
a fence-looking content line ending a Markdown example early in
`agentic-docs/scripts/check_plans.py`, preserve diagnostics after actual
closers, and add offline regression coverage through the existing CLI.

Three fresh gpt-6.2-astra sessions per condition started on clean commits in
separate clones and directories. Run order was randomized. A included all
repository text. B kept the root and agentic-docs material. C's only
instruction was “Work locally. Verify your change.” Scripts, rule fixtures and
tests were identical. Each available skill was registered in the isolated
installation. The catalogs contained 27, 1 and 0 entries respectively. A
included the explicitly invoked go skill on disk. Its metadata disables
implicit invocation.

Eight equally weighted CLI probes exercised suffix text, four-space indentation,
the wrong marker, a short marker, a longer closer, trailing whitespace,
a backtick in a backtick opener's info string, and a heading outside a fence.
A separate gpt-6.2-sol session received anonymous patches stripped of commit
IDs, branch names, scores and executor notes. It awarded one point for a CLI
regression and one for keeping the patch confined to the requested behavior.
The pre-registered rule retained a larger condition only for a median gain of
at least two points. The task, probes, scoring weights and threshold were fixed
before the first run.

The preliminary nine runs also scored 9/10, but repository skill descriptions
were missing from the injected catalog. Only the second nine runs contribute
to [the scorecard](scores.tsv). The only missed probe in every run was the
backtick in the info string. The repaired checker has regression coverage for
this case and false closers.

Every injected root and catalog was checked against the corresponding session
record. The command transcripts show explicit reads of the minimal root in all
three C runs. No run explicitly opened a skill body or reference. File listings
were not counted as content reads. The traces cover model-visible tool
commands, not operating-system file-access events. No score gain or loss
attributable to extra text was observed. The other 27 skill domains were
not evaluated; this comparison only exercised maintenance of the plan checker.

## Inventory

[The inventory](inventory.tsv) contains baseline paths and Git blob sizes for
all 281 tracked files, including all 136 Markdown files (836,259 bytes).
For 147 documentation, metadata, template or evaluation files the final column
maps baseline line ranges to the audit's classification. R denotes a statement
restating code or structure, M a candidate for mechanical enforcement, J a
judgment or external contract, and N structural or example material. Combined
labels indicate mixed content. A dash denotes other assets, executable
implementation, configurations and tests. The labels cover 4,655 source
units; they are model-assisted classifications, not proof that a replacement
check exists. Removal decisions require checking the owning implementation.

The README catalog and entry-point conventions now have executable checks.
The scaffold's dry run supplies the file catalog, and the plan checker and its
tests own its limits. Distribution, authoring and documentation-generation
decisions used outside this task remain available.
