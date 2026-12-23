# Decision table

Put one table in the pull request body. Either header row works:

```markdown
| モデル | 根拠 | なくした場合 | ほかの形 |
| --- | --- | --- | --- |
| `RouteViewer` | 閲覧者を事業所別に追加したいという要望（ABC-38） | ルートごとに閲覧者を登録できない | 複数の社員を登録するため、列では保存できない |
```

```markdown
| Model | Evidence | If removed | Alternative |
```

- **根拠 / Evidence** cites something a reader can open or recount: an issue (`ABC-38`, `#12`), a
  link, a path in backticks, or a count (`580 件`, `580 rows`).
- **なくした場合 / If removed** names what users or the system can no longer do.
- **ほかの形 / Alternative** says why a column, fixed choices, or free text does not fit. A model
  with a name or label column must mention `TextChoices`, because it may only be a list of values.

One row can cover several models when the same reasons hold for all of them.

## What the check does

`scripts/model_decisions.py` finds the models added since the base: concrete Django models in
`models.py` and `models/`, and the first column of `モデル` / `Model` tables in `docs/data-models/`.
Code checks that each one has a complete row with a citation.

With `--jev`, Jev (TypeSafe) then judges what code cannot: whether the evidence is a request, a count, or a use;
whether the loss is concrete; and whether an alternative was weighed. The model name and the three
cells leave the machine, so keep personal names, amounts, and customer text out of them. The questions and thresholds are at the top of the script.

| Exit | Meaning |
| --- | --- |
| 0 | Every added model is recorded. Unsettled judgments are printed as notes |
| 1 | A row is missing, incomplete, or clearly gives no reason |
| 2 | The change could not be read, or Jev did not answer |

The key comes from `TYPESAFE_API_KEY` or `~/.config/typesafe/api_key`. Without a key,
only the checks in code run. Before changing a question or a threshold, read the
[official TypeSafe skill](https://github.com/typesafe-ai/skills) and try the new wording on rows
that should pass and rows that should fail.

`check-pr OWNER/REPO N` reads a pull request from GitHub; `--mine` passes one that someone else
opened.
