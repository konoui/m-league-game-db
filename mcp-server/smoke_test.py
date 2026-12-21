"""展開した .mcpb の動作確認（release-mcpb.yml の Smoke test から呼ぶ。手元でも同じように動かせる）。

展開した .mcpb のディレクトリで、同梱の uv.lock の依存を使って実行する:

    MLEAGUE_DB=<database.duckdb> MLEAGUE_CACHE_DIR=<作業用ディレクトリ> [EXAMPLES_SHA=<コミット>] \\
      uv run --locked --directory <展開した .mcpb> python <このファイルの絶対パス>

EXAMPLES_SHA を指定すると、そのコミットの zip からクエリ例を取得し、同梱版と同じ件数か、
DB で EXPLAIN がすべて通るかも確かめる。.mcpb をビルドしたコミットを指定する（push 済みであること）。
"""
import os
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path.cwd() / "src"))
import server  # noqa: E402


def check_examples(sha: str) -> None:
    """取得したクエリ例が同梱版と同じ件数で、DB で EXPLAIN がすべて通るか。"""
    server._download_examples(sha)
    fetched = server._load_examples(server.CACHE_QUERIES)
    bundled = server._load_examples(server.BUNDLED_DOCS / "queries")
    assert fetched.keys() == bundled.keys(), (len(fetched), len(bundled))
    failed = fetched.keys() - server._explainable(fetched)
    assert not failed, failed


def check_guards() -> None:
    """取得した SQL を実行しないこと（複数文・EXPLAIN ANALYZE は検証で外す）と、zip の名前で外に書かないこと。"""
    assert not server._explainable({"multi": {"sql": "SELECT 1; SELECT 2"}, "analyze": {"sql": "EXPLAIN ANALYZE SELECT 1"}})
    assert server._safe_child(server.CACHE_QUERIES, "D:evil") is None
    assert server._safe_child(server.CACHE_QUERIES, "..") is None
    try:
        server.run_sql("SELECT * FROM read_csv('/etc/hosts')")
    except server.ToolError:
        pass
    else:
        raise AssertionError("外部ファイルの読み込みが拒否されていない")


def check_tools() -> None:
    assert server.BUNDLED_DOCS.name == "docs", server.BUNDLED_DOCS
    assert server.search_query_examples("連続1着", include_sql=False)
    assert server.get_doc("glossary").startswith("#")
    assert server.get_doc("tables").startswith("#")
    assert server.list_tables()
    assert server.describe_table("game")["columns"]
    assert server.run_sql("SELECT count(*) FROM game")["rows"][0][0] > 0
    assert server.find_player("ささき")


def check_concurrency() -> None:
    """ツールは別スレッドで同時に呼ばれる。接続を開いたまま次の接続を開いても失敗しないか。"""
    errors = []

    def call() -> None:
        try:
            server.run_sql("SELECT count(*) FROM game")
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    held = server._connect()
    try:
        threads = [threading.Thread(target=call) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        held.close()
    assert not errors, errors


def main() -> None:
    sha = os.environ.get("EXAMPLES_SHA")
    if sha:
        check_examples(sha)
    else:
        print("EXAMPLES_SHA がないので、クエリ例の取得の確認を省きます", file=sys.stderr)
    check_guards()
    check_tools()
    check_concurrency()
    print(server.database_info())


if __name__ == "__main__":
    main()
