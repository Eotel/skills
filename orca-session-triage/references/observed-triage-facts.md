# Observed triage facts

<!-- triage-retro-managed -->

- Bash の shell は zsh なので、set -- $spec は語に分かれない（$1 に「パス 番号」がまとめて入り、rm_check の出力が JSONDecodeError になる）。引数は直接書くか ${=spec} を使う <!-- triage-retro:de0ded24-abd4-5f67-992c-b08ebef4f2a5 -->
- spawn-lane は指示書に書いた PR・issue 番号を、触らない・照合だけの記載でも重複と数えて duplicate_reference で止まる。why に出た作業場が別件と確かめてから --force で起動する <!-- triage-retro:f169fab9-5d13-52d5-82f8-58662dcacc90 -->
- launchd・env -i から claude を呼ぶとき、CLAUDE_CONFIG_DIR があっても USER が無いと claude auth status は loggedIn false。USER も渡すと authMethod claude.ai・subscriptionType max になる <!-- triage-retro:0345e24a-51b3-5302-934e-34fd02c7b4d2 -->
- retro の worker が「claude -p exited 1: 」だけで失敗したら、同じ引数を env -i で再現して stdout の JSON の result を読む。OAuth 切れなら CLAUDE_CONFIG_DIR に claude-profiles/selected-host の中身を渡すと通る <!-- triage-retro:e14aa8bb-bb72-58fa-95e0-39b338f65925 -->
- gh --jq の式では ' で文字列を書けない（jq の文字列は " だけで、unexpected token "'" になる）。シェルの二重引用とぶつかるときは、gh pr view --json の出力を Python で整形する <!-- triage-retro:a37390b5-2f98-5b4f-9086-b16f7b2b9fc1 -->
- Backlog のコメントは bee issue view --comments --json の JSON に入らない。bee api issues/<KEY>/comments -f order=desc -f count=N で取る（パスに ?order=… を付けると出力が空になり JSONDecodeError） <!-- triage-retro:6e3a812c-515f-59ba-9d2a-43386696dffe -->
- 帳票・画面の見た目を選ぶ問いは、文だけで伺わない。担当に、全体の中の位置を枠で示し案を同じ文字列で描いたページを作らせ、open を確かめてから AskUserQuestion で伺う。 <!-- triage-retro:278f9552-ece6-581b-9afe-e47aaf716582 -->
- AskUserQuestion の答えで、選んだ選択肢（投稿・merge など外へ出す操作）とメモが食い違うときは、許可として担当へ渡す前に読みを 1 問で確かめる。先にメモ付きのまま渡したら、確かめた答えで上書きを送る <!-- triage-retro:a39ef175-0051-5f45-a8c5-12ae7f2a7eb5 -->
- 組織の secret が repo に渡っているかは、gh secret list --org（組織の管理者以外は 403）ではなく、gh api repos/<o>/<r>/actions/organization-secrets で読む。repo の secret は gh secret list -R で読む。 <!-- triage-retro:4974278a-ada9-57d1-8614-a51d99d22fa1 -->
- 投稿の下書きに「分かりやすく」と回答された場合は、定時の担当が修正する。確認する点に番号を付け、各項目の用途を説明し、修正した全文をプレビューに添えて改めて確認する。 <!-- triage-retro:e82f8cc6-aa1e-545e-b840-2d2b77e33520 -->
- `review-pr` の結果を担当へ中継するときは、Asana のレビュー状態は人の正式レビューと PR コメントに基づくことを伝える。独立レビューだけが届いた段階では「レビュー待ち」を維持する。 <!-- triage-retro:dcb16535-cf96-5c79-9e02-2a8278fca50a -->
- `gh search prs --reviewed-by USER --updated ">=DATE"` は PR の更新日で絞り込み、結果は `--limit` 件まで返す。当日のレビューを確認するときは、各 PR の `gh pr view --json latestReviews` で対象 reviewer の `submittedAt` を照合する。 <!-- triage-retro:26a1db41-087b-5450-a933-6ed595c5df3f -->
- UTF-8 の途中で切れたデータを macOS の `cut -c` に渡すと `Illegal byte sequence` で終了する。長い行を抜粋するときは、Python で `errors="replace"` を指定して UTF-8 としてデコードし、文字単位で切り詰める。 <!-- triage-retro:b2f1732c-d719-58ff-85ee-3293a001773c -->
- 定時のタブが作業場のコメント（要判断・回の結果）を書くときは orca worktree set --worktree path:<作業場のパス> --comment "<文>" を使う。orca worktree --help には comment が出ないので、命令は orca --help で引く <!-- triage-retro:ea956139-2a62-5106-9cd3-71aca0de687d -->
- taihei-cvm-server の dry-run・照合の JSON は contract_id（または会社事業所コードと工番の組）で抽出・集計する。工番（contract_number）は会社事業所の間で重複する（例: 1060 と 1080 の M230167）。 <!-- triage-retro:0b14a9c1-f81c-5378-9275-e4bb16b7f2d6 -->
- 伺う前と答えを送る前に、問いを受信箱の ask に結び付け、同じ担当の後続の ask で前提が変わっていないかを道具で確かめる。 <!-- triage-retro:e618a8aa-2076-4dfe-ae01-4499ecdcec05 -->
- inbox_read.py answered は引き継ぎの報告時刻より後に lead_decisions へ記録した鍵を照合して満たしたと扱い、不足分は雛形と命令を表示して --decision-file で一括登録できるようにする。hourly_state.py answered の拒否にも record の命令を表示し、既存の承認検査は維持する。 <!-- triage-retro:116648ff-9fed-4401-acca-a472c2b1117f -->
- 定時の回が stale-asks などの保存済みの read を自作の命令なしで参照できるようにする。stale-asks の全行に id を設定し、未提示と提示済み・未回答を古い順に5件ずつ書き出す waiting-list と、保存結果を1行1件で一覧表示する show を追加する（前回との差分は含めない）。 <!-- triage-retro:8c7c7267-1bf6-4d0f-a0e6-daaad55fab79 -->
- 三浦さんの委任で astra が対応する。harness#207 と異なり scan_sessions.py の API_ENDED と USAGE_LIMIT は agy の上限を認識しないので、agy の上限の文を加え、定時の通知と stall_watch.py の合図にも「利用上限」として反映する。 <!-- triage-retro:28b397eb-e3ce-4ab1-83c4-cf3001762a01 -->
- hourly_read.py の report_customer_replies が、「顧客への未返信」の候補を種別つきで集め、最終報告に書く課題キーの全件と種別ごとの件数を最初から表示する。 <!-- triage-retro:c0ee7153-d425-486c-ab43-f69421ccced0 -->
- stop_check.py の customer_reply_reason は、同じ read の「顧客への未返信」を全件含む最終報告が一度通ったら、その後の発言では同じ read を照合しない。照合するのは今のとおり Stop の時点の最後の発言だけとする（9ba20d6c・e29a7948）。 <!-- triage-retro:c12bb589-1bd0-4602-b489-768a2ccd9aac -->
- close-finishedは変化した作業場だけ再検査し（照合失敗も再検査、削除直前検査は維持）、時間上限を設け定時報告と分離。run-use後も担当端末を識別可能と確認後、Run照合をcoordinator_handle判定にし、不明なタブは残す（scan_sessions.py:1050、close_tabs.py:342、hourly_read.py:1014–1033） <!-- triage-retro:ae0f58c1-b5d3-4b40-8973-2fa7eb64917c -->
