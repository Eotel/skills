# Criteria

## Keep or drop

Answer three questions for both options, then compare.

| Question | Points to dropping | Points to keeping |
| --- | --- | --- |
| What stops working without it? | Nothing anyone asked for | A named screen, process, or legal record |
| Is the same fact stored elsewhere? | Yes, and it can be derived | No |
| Which rules must be added to live without it? | None | Several, or rules on a shared API |

- Store a fact once. Add a column for speed only after a measurement shows the query is slow.
- Give one model one role. When a model looks generic, move each extra role to where it belongs
  before deciding to drop the model.
- Fewer models is not the goal. Splitting one record across three places to remove one model
  usually costs more than it saves.

## Model, fixed choices, column, or free text

| Form | Use it when |
| --- | --- |
| Fixed choices (`TextChoices`) | Code branches on the value, or the list almost never grows |
| Model | An administrator adds values without a release, or a value owns other data such as members |
| Column on an existing model | There is at most one value per row and it changes with that row |
| Free text | The wording differs by place and nothing branches on it |

When one row takes several values from a fixed list, keep the values as choices and store only the
assignments as rows. Count how often the list has actually grown before calling it editable.
If the column stores a code either way, starting with choices leaves room to add a model later.

## Foreign key or code reference

- Use a foreign key when both sides must be consistent in one transaction.
- Use a code when a transaction refers to master data that changes on its own.
- Normalize when you can name the inconsistency it prevents.
