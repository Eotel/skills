# 原稿の検査

スクリプトは登録済みの表現を拾う。文脈による適否は判断せず、自動置換もしない。
候補が出たら前後の文を読み、`word-choice.json` の `keep_when` も確認する。
残す表現について説明が求められた場合は、その文で適切な理由を伝える。

## 使い方

スキルのディレクトリを基準にした例。別の場所で実行する場合はスクリプトの
パスを指定する。ファイルは変更されない。

```bash
scripts/check_japanese.py draft.md
scripts/check_japanese.py draft.md reply.md --format json
scripts/check_japanese.py < draft.md
scripts/check_japanese.py --input-format text < message.txt
```

入力を省略するか `-` を指定すると標準入力を読む。ディレクトリの一括探索は
行わない。人が読む原稿を指定し、内部メモまで検査対象に広げない。

通常の Markdown のコードフェンスとインラインコードは除外する。
`--include-code` または `--input-format text` で、その部分も検査できる。
Markdown の完全な構文解析は行わないため、引用やリストの中の複雑な
コードブロック、HTML、リンク先、正式名称などは文脈を読んで判断する。
コード内でも利用者に表示するメッセージは、文字列を取り出して検査する。

## 結果の扱い

位置は行・列ともに 1 始まりで、列は Unicode の文字数で数える。
JSON の `findings` には位置、該当箇所、行全体、見直す理由、言い換えの候補、
残す場面を含める。候補がない場合は空の配列になる。

通常の終了コードは候補の有無によらず `0`。`--fail-on-findings` を付けると
候補がある場合に `1` を返す。入力の読み込みに失敗した場合などは `2`。
`1` は「原稿を見直す」という意味で、単語の使用が誤りだと断定するものではない。
適切な用語が残る原稿に、この終了コードをそのまま投稿の必須条件として使わない。

「版」は番号や「この版」などの表現と、かなのあとの「版」（履歴の版、提出した版）を
拾う。ソフトウェアか書籍かは判断しない。「出版」「版画」「日本語版」などは通常の
検出対象から外れる。
「出る」「読む」「置く」は活用した形を拾い、動作主が人かシステムかは判断しない。
拾うのは、助詞か「て」の直後、または前にかな・漢字が無い位置の動詞だけ。複合動詞
（呼び出す、読み込む、置き換える、据え置く、見直す前）は検出対象から外れる。
ほかの語でも、専門用語や自然な日常表現を候補として拾う場合がある。
検出されなかった表現や、文章全体の自然さも別途確認する。

## PPTX・XLSX の検査

人に渡す PPTX・XLSX は、提出前に `deck_lint.py` で検査する。

```bash
~/.agents/skills/natural-japanese/scripts/deck_lint.py --names-file ~/.claude/hooks/deck-honorifics.txt 資料.pptx
~/.agents/skills/natural-japanese/scripts/deck_lint.py --names-file ~/.claude/hooks/deck-honorifics.txt 資料.xlsx
```

- 両形式で取引先の敬称を検査する。
- PPTX では、注記、ノートに残った文、負の寸法、スライドとノートの文に含まれる `word-choice.json` の表現を検査する。表現の指摘は文脈を確認し、修正の要否を判断する。
- XLSX では、セルのコメントとメモ、非表示のシート・行・列を指摘する。「仮定・前提・未確認・計算用・社内・メモ」を含むシート名と、これらの語で始まる注記のセルも指摘する。

指摘があれば終了コード `1` を返す。

## 候補を追加する場合

`word-choice.json` の `rules` に、安定した `id`、語、正規表現、理由、
言い換えの候補、残す場面、文脈つきの例を追加する。正規表現は Python の
`re` で扱い、空文字列には一致させない。検出例と不要な検出を避ける例を
`tests/test_natural_japanese_scripts.py` に追加する。

読みやすさ全般を検査する既存の
[textlint の AI writing プリセット](https://github.com/textlint-ja/textlint-rule-preset-ai-writing)
がある場合は併用する。このスクリプトは語の見直し候補を補うもので、
そのプリセットと同じ検査は行わない。
