---
name: data-model-review
description: Decide which data models a design keeps, drops, merges, or turns into a column or a fixed list of choices, and record the evidence. Use when designing, adding, or reviewing database models, ERDs, or data-model documents.
---

# Data model review

Review every model in the design, including the ones nobody asked about. Finish the review before
presenting the design.

1. **List the models** the design adds, keeps, and removes. An objection to one model applies to
   its siblings: review them all by the same criteria.
2. **Find the evidence** for each model: a request, a count from real data, or a process that reads
   it. "It exists today", "a sibling system has it", and "I proposed it" are not evidence. Write
   an unmeasured count as unmeasured.
3. **Compare keeping and dropping** each model with
   [references/criteria.md](references/criteria.md), which also decides between a model, a fixed
   list of choices, a column, and free text, and between a foreign key and a code reference.
4. **Judge the user's idea like any other.** "Wouldn't X be enough?" asks for a comparison. Give
   the points against the user's option as well, and say so when a comparison changes your earlier
   recommendation.
5. **Show the change as old model → new model**: merged, split, dropped, or new, with the reason.
   A list or a count of models does not show it. Name every search, screen, or output that a
   dropped model takes away, and let the user choose.
6. **Record the decisions** in the pull request body, in the table defined in
   [references/record.md](references/record.md), and check them:

   ```sh
   scripts/model_decisions.py check BODY.md --repo-dir CHECKOUT --base main --jev
   ```

   `--jev` sends each row to TypeSafe. Keep personal names, amounts, and customer text out of it.

Leave a model without evidence out of the first version when it can be added later without
migrating existing data.

## Done

- Every added model has a decision row, and `model_decisions.py check` exits 0.
- Each point it reports as unsettled is either rewritten or explained to the user.
