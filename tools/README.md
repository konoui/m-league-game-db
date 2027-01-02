# tools

## export_tenhou6.py

データベース（DuckDB 版）から、[天鳳](https://tenhou.net/)の牌譜ビューアで開ける URL を作る。天鳳形式の JSON も出力できる。実行には [uv](https://docs.astral.sh/uv/) が必要。

### 準備

DuckDB 版をダウンロードし、リポジトリの直下に展開する。

```bash
curl -L -O https://github.com/konoui/m-league-game-db/releases/latest/download/duckdb.zip
unzip duckdb.zip database.duckdb
```

### 使い方

```bash
# 全シーズン
uv run tools/export_tenhou6.py

# シーズンを指定する
uv run tools/export_tenhou6.py --season 2026-27

# 試合を指定する
uv run tools/export_tenhou6.py --game-id 2026-27-regular-060-A1

# 天鳳形式の JSON だけを出力する
uv run tools/export_tenhou6.py --season 2026-27 --json-only

# 標準出力ではなく tenhou6/ のファイルに書く
uv run tools/export_tenhou6.py --season 2026-27 --out tenhou6
```

| オプション    | 内容                                                                      |
| ------------- | ------------------------------------------------------------------------- |
| `--season`    | 対象のシーズン（例: `2026-27`）。省略すると全シーズン                     |
| `--game-id`   | 対象の試合（例: `2026-27-regular-060-A1`）。`--season` とは同時に使えない |
| `--json-only` | URL ではなく、天鳳形式の JSON だけを出力する                              |
| `--db`        | DuckDB 版のデータベース。既定はリポジトリ直下の `database.duckdb`         |
| `--out`       | 標準出力ではなく、指定したディレクトリのファイルに書く                    |

### 出力

標準出力に、1 局を 1 行で書く。

- URL（既定）: `<試合 ID>`、`<局>-<本場>`、URL をタブで区切る
- JSON（`--json-only`）: 1 行が 1 つの JSON

```
$ uv run tools/export_tenhou6.py --game-id 2026-27-regular-060-A1 | cut -c 1-80
2026-27-regular-060-A1	1z1-0	https://tenhou.net/5/#json=%7B%22title%22%3A%5B%22M
2026-27-regular-060-A1	1z2-0	https://tenhou.net/5/#json=%7B%22title%22%3A%5B%22M
...
```

`--out` を付けると、標準出力ではなくファイルに書く。同じ名前のファイルは上書きする。

- URL: 1 試合を 1 ファイルにして、`<出力先>/<シーズン>/<試合 ID>.txt` に書く。行の形は標準出力と同じ
- JSON: 1 局を 1 ファイルにして、`<出力先>/<シーズン>/<試合 ID>-<局>-<本場>.json` に書く

補足:

- 試合 ID: `<シーズン>-<ステージ>-<ステージ内の日番号>-<卓><その日の試合番号>`。例は 2026-27 レギュラーシーズンの 60 日目、A 卓の第 1 試合。[m-league.konoui.dev](https://m-league.konoui.dev/) の試合 ID と同じ
- 局: `1z1` は東 1 局、`2z4` は南 4 局
- 配牌は牌の種類の順に並ぶ。データベースに配られた順の記録がないため
- 配牌が 13 枚ない局は、データベースに配牌の記録がないため飛ばし、標準エラー出力に表示する
