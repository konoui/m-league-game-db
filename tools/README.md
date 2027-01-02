# tools

## export_tenhou6.py

データベース（DuckDB 版）から天鳳形式の牌譜を作る。実行には [uv](https://docs.astral.sh/uv/) が必要。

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
```

| オプション | 内容                                                              |
| ---------- | ----------------------------------------------------------------- |
| `--season` | 対象のシーズン（例: `2026-27`）。省略すると全シーズン             |
| `--db`     | DuckDB 版のデータベース。既定はリポジトリ直下の `database.duckdb` |
| `--out`    | 出力先のディレクトリ。既定はリポジトリ直下の `tenhou6/`           |

### 出力

1 局を 1 ファイルにして、`<出力先>/<シーズン>/<試合 ID>-<局>-<本場>.json` に書く。同じ名前のファイルは上書きする。
試合 ID は `game` テーブルの `m_league_game_id`。

例: `tenhou6/2026-27/L001_S025_0060_01A-1z1-0.json`（1z1 は東 1 局、2z4 は南 4 局）

- 配牌は牌の種類の順に並ぶ。データベースに配られた順の記録がないため
- 配牌が 13 枚ない局は、データベースに配牌の記録がないため飛ばし、標準エラー出力に表示する
