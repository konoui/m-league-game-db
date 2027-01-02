# m-league-game-db

M リーグの試合情報 SQLite データベースの配布と、そのデータベースに対する SQL クエリ例を管理するリポジトリ。

## 構成

- `queries/<description>/`: クエリ例の正。`query.sql`（SQL 本体）、`meta.json`（description, plan, tables, checks）、`result.json`（固定した版の DB での実行結果と、その版）、任意の `PLAN.md`（作成時の計画と検証の記録）
- `schema/meta.schema.json`: `meta.json` の JSON Schema
- `query-examples/`: `queries/` から生成する公開用 Markdown。**手で編集しない**
- `TABLE.sqlite3.md`, `TABLE.duckdb.md`, `DB_CHANGELOG.md`, `DB_NAMING.md`, `PAI_FORMAT.md`, `YAKU_NAMES.md`: m-league-score-sheet の sync-db-docs ワークフローが main へ push する。直接編集しない
- `tools/`: データベースの利用者向けのツール（天鳳形式の牌譜の作成）。使い方は `tools/README.md`
- `database.sqlite3`: `scripts/make.sh` でコピーするか、リリースからダウンロードする（git 管理外）

## クエリの作成・修正

- 新規作成: `create-query` skill
- 既存クエリの見直し: `review-query` skill
- 形式・命名・品質基準: `.claude/skills/create-query/references/query-format.md`

hook（`.claude/settings.json`）:

- PostToolUse: `queries/` 配下を編集すると、そのクエリを `scripts/validate.py check` で検証する
- Stop: 未コミットの変更があれば、変更したクエリの検証（schema や validate.py の変更時は全件）と `render.py --check` を実行し、失敗したら作業を続けさせる

## コマンド

```bash
uv run scripts/validate.py check [--fix] [queries/<description> ...]   # 検証（SQLite・DuckDB での実行と、result.json との一致）
uv run scripts/validate.py update-result [queries/<description> ...]   # result.json を作り直す
uv run scripts/render.py [--check]                                     # query-examples/ を生成
```

`queries/` を変更したら、コミット前に `check` と `render.py` を実行する。`check` が result.json との不一致を出したら、差分が意図した変更かを確かめてから `update-result` で作り直す。スキーマの変更に追従したクエリは `update-result --release latest` で DB の版を進める。CI（`.github/workflows/validate-queries.yml`）でも同じ内容を検査する。
