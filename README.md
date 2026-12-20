# ai-route

Claude ではなく opencode・Antigravity・Codex に手作業を振り分け、各社の利用枠が同じくらいの速さで減るようにする小さな CLI です。Python 3 の標準ライブラリだけで動きます。Antigravity は 2026-12-31 まで候補になります。

## 使い方

```sh
./ai-route status
./ai-route pick --size m
./ai-route pick --size s --json
./ai-route run --size l --dir ~/code/project --prompt-file prompt.md
./ai-route run --size s --dir . --prompt-file prompt.md --agent codex
./ai-route learn
./ai-route report
```

`run` は prompt ファイルの内容を引数にして作業役を前面で起動し、終了コードをそのまま返します。`--agent` で作業役を、`--model` でモデルを強制できます。使用率は `orca-ide account list --json` から取得します。

設定は `~/.config/ai-route/config.json` に置けます。`expires`（作業役・日付）、`models`（作業役・大きさ・モデル）、`commands`（作業役・コマンド文字列または配列）を指定でき、省略した値は組み込みの既定を使います。コマンド内では `{model}`・`{prompt}`・`{dir}` を使えます。

## 考え方

各枠の経過割合を `1 − 残り時間 ÷ 枠の長さ` とし、直線の予算より何ポイント先に使っているかをリード（`使用率 + 見込み − 経過割合 × 100`）とします。全部の枠のリードの最大値をその作業役の負荷にし、最も小さい作業役を選びます。見込み後が 90% を超える作業役、期限切れ、status が ok でない作業役は選びません。`status` の表には見込みなしのリード（`使用率 − 経過割合 × 100`）を表示し、Claude のリードが作業役の最小値より 15 ポイント以上大きいときに助言を出します。

見込みの初期値は s=1%、m=4%、l=12% です。実行前後の差を同時実行数で割り、作業役・モデル・大きさ・枠ごとに指数移動平均（新しい値 0.3）で更新します。記録は `~/.local/state/ai-route/runs.jsonl`、見込みは同じ場所の `estimates.json` に保存します。

## 開発

```sh
python3 -m unittest -q
```

## ライセンス

MIT。[LICENSE](LICENSE) を参照。

使用率が読めない(Orca が動かない)ときは、警告を出して先頭の作業役(opencode)に回します。
