# Pre-PR verification

Choose the input and expected result before changing the implementation. Use the
contract's `verification.boundary_cases` if provided. For a behavior change that
did not arrive with a contract, choose one or two cases from the spec or the
reported symptom. For example, a CLI that checks a receipt should exercise a
current receipt and one carried over from the previous attempt. A form that
replaces a saved value should exercise clearing the value as well as entering it.
For a follow-up fix, replay the original counterexample and exercise one adjacent
case that could have been affected by the fix.

For the three to five selected PRs that can extend an existing model, use the
repository's model and runner before implementation. For a state transition or
concurrent operation, specify the finite states, interleavings and invariants in
`specs/` or the project's established model directory, and run TLC. For a
finite input boundary, check the constraint with Z3 or exhaustively evaluate the
property over the defined input classes. Record the model scope, the tool
version, command, result, number of states or cases when available, and elapsed
time. An unfinished search or Z3 `unknown` leaves the model check unverified.
Turn each relevant counterexample into a regression test at the implementation
boundary and include both results in the PR's verification section.

After committing, check the same body file and PNG paths that will be passed to
`gh pr create`. Use the destination's default branch as the base. For an
enrolled Harness PR, pass a new file path to the `pr` skill checker with
`--receipt`. After creation, combine the receipt with the PR number and record
the added work in the Harness [trial instructions](https://github.com/Eotel/harness/blob/main/docs/pr-quality.md).
Repeat the check and create a fresh receipt when the head or body changes.
After editing on GitHub, read the published body back and update the trial record.
Run the normal independent review for code PRs.
