# 採用台帳

`scripts/ledger.py list` は、案の ID・状態・優先度・提案の順で、1 件を 1 行に出す。
`list --json` の最上位は `{"items": [...]}` で、`items` に各案の詳細が入る。各案の ID は `proposal_id` で、`id` は案を出した行の UUID。
`list --id <案の ID か 8 文字以上の頭>[,…]` は、名指した案だけを名指した順に返す。一致しない ID があれば、名指して失敗する。

各 Mac の `~/.local/share/adoption-triage/events.jsonl` に追記する。`scripts/ledger.py collect` は SSH で別の Mac の記録を読み、`imports/` に Mac 別の写しを原子的に保存する。元の記録は変更しない。接続先は `~/.config/adoption-triage/hosts.json` の `hosts` 配列（`name`, `ssh_target`, `remote_path`）で指定する。`name` は写しのファイル名に使う固定の識別名で、OS のホスト名と一致させる必要はない。Mac の改名後も同じ `name` を使う。`remote_path` はその Mac の記録の絶対パスとする。

画面を動かす Mac の設定だけに、最上位の `"decision_writer": true` と固定の `"name": "board"` を置き、他の Mac を `hosts` に列挙する。提案元の Mac の設定は `{"trusted_writer":"board","hosts":[]}` とし、逆向きの SSH 接続は使わない。画面側の `collect` は他の Mac の記録を取り込んだ後、統合した記録を SSH で各 Mac の `receive` に送って採用判断を配る。採用後に画面側で `collect` を実行すれば、提案元は判断を読み、`record` で実施結果を追記できる。画面側がもう一度 `collect` すると結果が戻る。`receive` は設定済みの判断元だけを受け入れ、既存行の削除と書き換えを拒否する。Mac 間の新着行で並び順が変わっても、内容が同じ行は保持する。その他の Mac に判断の行があれば、収集を拒否する。

`proposal` 行は `id`, `ts`, `host`, `type`, `proposal_id`, `source`（`session`, `worktree`）, `fact`, `proposal`, `reason`, `recommendation`（`adopt` / `reject`）, `priority`（`high` / `normal` / `low`）, `evidence`（配列）, 任意の `target` を持つ。整理で出す案は、任意の `merges`（この案にまとめた案の `proposal_id` の配列）、`retires`（この案で取り下げる案の配列）、`confirms`（入っているのに `applied` の記録が無い採用済みの案の配列）を持つ。1 つの案は、同じ案を 2 つの関係に並べない。先の案は、確認待ち・保留か採用済みで未実施で、ほかの決まっていない案や採用済みの案にまだ含まれていないものに限る。`merges` は採用済みの案を断り、`retires` か `confirms` を案内する。`confirms` は採用済みの案だけを受ける。`list --json` は各案に、まとめ先の `merged_into`、取り下げの案の `retired_by`、実施の確認の案の `confirmed_by` を返し、`--candidates` は整理の候補だけを返す。整理で出した案を `decide` で採用すると、同じ書き込みで先の案を閉じる。確認待ち・保留の案は却下、`merges`・`retires` に直接並べた採用済みで未実施の案は取り消しにし、`reason` を「統合先「…」を採用」または「取り下げの提案「…」を採用」とする。閉じたまとめた案の先へ進むときは、確認待ち・保留の案だけを閉じ、採用済みの案は採用のまま残す。出力の `closed` に、その判断を返す。`confirms` の先の案には、最後の採用の判断に `applied`（`actor` は判断した人、`result` は「実施の確認「…」を採用」）を記録し、出力の `confirmed` に返す。`retires` か `confirms` だけを持ち `merges` を持たない案は、採用の時刻で実施済み（`implemented_at`）になる。実施済みの案は変えない。整理で出した案を却下・保留したときは、先の案を変えない。閉じた案は採用し直せる。却下した整理の案を採用・保留に戻すときは、先の案がほかの整理に含まれていれば断る。同じ案の根拠を足す `evidence` 行は共通項目、`source`、`evidence`（配列）を持つ。`decision` 行は共通項目、`proposal_id`, `decision`（`adopt` / `reject` / `hold` / `revoke`）, `actor`, 任意の `reason`, `result`, `undo` を持つ。実施担当は `execution` 行（共通項目、参照した判断の `decision_id`、`outcome` は `applied` / `reverted` / `failed` / `handed_off`, `actor`, `result`, 任意の `undo`）に変更の結果と取り消し方を追記する。`handed_off` は、振り返りの worker が採用された道具の直しや上流への報告を自分では行わず、担当へ渡したことを示す。担当は実施したら `applied` を記録する。指揮の道具（spawn-lane・send）は、指示書や本文に採用済みの案の ID（8 文字以上）か、ボードの採用の通知の受信箱の id があると、`actor` に担当の作業場の名前を入れた `handed_off` を記録する。担当は完了の報告を `triage-notify --kind done --applied <案の ID か通知の id>` で送ると、同じ報告で `applied`（`actor` は作業場の名前、`result` は報告の id と本文の先頭）が残る。担当が done を送ってから 30 分を過ぎても `applied` の無い案は、指揮の道具が指揮に 1 回知らせる。`actor` が振り返りの worker（`triage-retro`）の `handed_off` だけの案は、担当がまだ決まっていない。別の Mac から古い判断に基づく実施結果が遅れて届いても、その判断の履歴として残す。`id` は各行の UUID、`proposal_id` は案件の UUID。時刻はオフセット付き ISO 8601。採用日・取り消し日は該当する decision の `ts`、実施日・復旧日は execution の `ts`。

提案は `scripts/ledger.py propose` に JSON を標準入力で渡す。同じ案の別の会話記録から得た根拠は `support` に渡す。採否は `decide`、実施の結果は `record` に JSON を渡す。`record` には実施開始時に `list --json` で取得した、対象の `adopt` または `revoke` の `id` を `decision_id` として必ず渡す。実施中に別の判断が入っても、結果を元の判断に結び付けるためである。これらの行には直前に確認した案件のイベントを `after_id` として記録し、Mac 間の時計がずれても採否と実施を順に読む。`list --json` は現状を返す。`owner <案の ID>…`（8 文字以上の頭でよい）は、案ごとに状態・担当・指示書・実施を 1 行で出す。担当は、最後の採用の判断の下の `applied` と振り返りの worker 以外の `handed_off` のうち最後の行の `actor`、指示書は最後の担当の `handed_off` の `result` にある「指示書 …」。`--json` は同じ中身を返す。`collect` は読めた Mac の写しだけを更新し、配布または収集に失敗した Mac と終了コードを返す。記録がまだない Mac は空の写しにする。`--events` と `--imports` で一時領域を指定できる。一時領域で `collect` するときは、写し用の `--config` も渡す。既定の hosts.json は本物の Mac を指すので、`collect` は既定以外の `--events`・`--imports` と既定の hosts.json の組み合わせを断る。写しの記録が本物の Mac に配られると、本物の記録にその行が無いため、以後の配布を各 Mac の `receive` が断る。詳しい引数は `--help` で確かめる。

同じ `id` の行は各写しで重複してよいが、内容が違えば読み取りを拒否する。収集済みの履歴は行の順序も含めて変更を拒否し、並行した収集は Mac ごとにロックして更新する。採否の操作は履歴を上書きしない。`revoke` は取り消しの判断を記録する。 `decide --expected-adoption-id ID` は現在の採用の decision ID を書き込みロック内で照合する。指定時の `reject` と `hold` は、該当する採用の `revoke` と新しい決定を一度に追記し、結果に `revoked: true` を含める。取り消しの実施結果を `record` するときは、この応答の `after_id` にある `revoke` の ID を指定する。ID が一致しなければ追記しない。実際の変更の取り消しは変更元の担当処理が行い、`record` で結果を残す。
## Effect reviews

Include an `effect_plan` when proposing a change whose impact can be measured.
Use `ledger.py propose` or [submit an evidenced proposal](submission.md).
Specify the number of days to observe after implementation, a metric and
comparable successful cases. Proposals created before this workflow need no
migration. For an existing proposal without a plan, the person adopting it
can supply the same object with `ledger.py decide`.

```json
{
  "after_days": 7,
  "metric": "Proportion of comparable runs requiring a retry",
  "comparison": "Successful runs with the same inputs and verification steps"
}
```

`ledger.py effect-due` lists implemented, still-adopted proposals whose next
review is due. The first date is calculated from the implementation date in JST.
Use `--as-of YYYY-MM-DD` to specify a cutoff. Each entry includes the review date,
the adoption decision ID and the implementation timestamp. Use the plan to
compare cases and interpret the counts. Give `ledger.py record-effect` the
proposal ID and decision ID from the list.

```json
{
  "proposal_id": "12345678-1234-1234-1234-123456789abc",
  "decision_id": "87654321-4321-4321-4321-cba987654321",
  "effect": "inconclusive",
  "basis": "One comparable run passed; there were too few observations to estimate a change.",
  "observed_from": "2027-01-10",
  "observed_to": "2027-01-17",
  "observations": 1,
  "next_review_on": "2027-01-24"
}
```

The `effect` values are `effective`, `ineffective` and `inconclusive`. Record
`inconclusive` if there are too few observations, including zero. Set
`next_review_on` to a date after the observation period so the review returns
on that date. If further observations are impractical, supply a `close_reason`
in place of the next date. An effective or ineffective result ends the review
and takes neither field.

The observation remains in `effect_reviews` in `list --json`. A new adoption has
its own decision ID and review history. Effect reviews leave adoption and
execution status intact. The proposal or adoption event carries `effect_plan`.
An effect review uses an `evidence` event with the adoption's `decision_id`, an
`observation` and an empty proposal evidence list. Earlier readers preserve
the event when syncing.
