# Agentic Docs Templates

Use this reference when creating a new docs scaffold from the bundled templates.

## Template Generation

Prefer the script:

```bash
scripts/bootstrap_docs.py --target /path/to/repo --dry-run
scripts/bootstrap_docs.py --target /path/to/repo
```

Review the dry-run output before generating a scaffold. For an existing project,
edit its documents in place and preserve local conventions.

## Plan Check

Vendor `scripts/check_plans.py` when the target repository needs plan validation
in CI or a stop hook. Run it with `--root /path/to/repo`. Review whether the
remaining steps still describe future work.

## Optional Templates

Templates under `assets/optional/` are not part of the default scaffold and
are not copied by `scripts/bootstrap_docs.py`. Copy them manually only when
the target repository needs them.

- `assets/optional/DESIGN.md` — Google Labs DESIGN.md (v0.1.0, format `alpha`)
  for visual design tokens. Use in frontend or UI repositories. The
  destination is the repository root.

  ```bash
  cp "$SKILL_ROOT/assets/optional/DESIGN.md" "$REPO_ROOT/DESIGN.md"
  ```

  Format reference: [design-md-format.md](design-md-format.md).

  Validate with the upstream CLI. Exit code `0` is not sufficient because
  unknown component properties are warnings — inspect JSON findings too:

  ```bash
  npx @google/design.md lint DESIGN.md
  npx @google/design.md lint --format json DESIGN.md \
    | jq '.findings[] | select(.severity == "warning")'
  cat DESIGN.md | npx @google/design.md lint -
  ```

## Cleanup After Copying

- Delete unused categories rather than leaving placeholders.
- Rename sections to match the target project vocabulary.
- Replace every `TBD` and any remaining `YYYY-MM-DD`.
- Add project-specific verification commands.
- Do not leave generic placeholder text in committed docs.
