# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=2,<3", "duckdb>=1.1,<3", "httpx>=0.27"]
# ///
"""M リーグ試合データベースのローカル MCP サーバー（教えてMリーグハカセ用）。

- DB は GitHub Releases の DuckDB 版を初回に取得してキャッシュする
  （既定: ~/.cache/m-league-game-db/。環境変数 MLEAGUE_DB で任意の .duckdb を指定可）
- SQL は読み取り専用・外部ファイルアクセス禁止・タイムアウト・行数上限つきで実行する
- スキーマ文書・用語集・クエリ例（queries/）をツールとして引ける
- クエリ例は同梱版に加えて、リポジトリの main から新しい版を取得し、手元の DB で EXPLAIN が通るものを使う

起動: uv run --script mcp-server/server.py   （stdio）
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import zipfile
from pathlib import Path

import duckdb
import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

logging.getLogger("httpx").setLevel(logging.WARNING)

HERE = Path(__file__).resolve().parent
# 拡張機能（.mcpb）では server.py の隣の docs/ に文書とクエリ例を同梱する。リポジトリ内ではリポジトリ直下を読む
BUNDLED_DOCS = Path(os.environ["MLEAGUE_DOC_ROOT"]) if os.environ.get("MLEAGUE_DOC_ROOT") else (HERE / "docs" if (HERE / "docs").is_dir() else HERE.parent)
# .mcpb では DB と同じリリースの文書をキャッシュから優先して読む。
# MLEAGUE_DB / MLEAGUE_DOC_ROOT を指定しているときは版が合わない可能性があるので、同梱側だけを使う。
USE_CACHE_DOCS = not os.environ.get("MLEAGUE_DB") and not os.environ.get("MLEAGUE_DOC_ROOT") and (HERE / "docs").is_dir()
RELEASE_REPO = os.environ.get("MLEAGUE_RELEASE_REPO", "konoui/m-league-game-db")
CACHE_DIR = Path(os.environ.get("MLEAGUE_CACHE_DIR", Path.home() / ".cache" / "m-league-game-db"))
CACHE_DOCS = CACHE_DIR / "docs"
DB_PATH = Path(os.environ["MLEAGUE_DB"]) if os.environ.get("MLEAGUE_DB") else CACHE_DIR / "database.duckdb"
TAG_PATH = CACHE_DIR / "release_tag.txt"

CHECKED_PATH = CACHE_DIR / "last_checked.txt"
UPDATE_INTERVAL_S = int(os.environ.get("MLEAGUE_UPDATE_INTERVAL_S", 24 * 3600))
_update_lock = threading.Lock()

# クエリ例は .mcpb に同梱した版に加えて、RELEASE_REPO の main から新しい版を取得してキャッシュする。
# queries/ を最後に変えたコミットを API で確かめ、変わったときだけ zip を取る。
# 確かめるのは DB を取得・更新したときと、前回から EXAMPLES_INTERVAL_S たったとき。
USE_CACHE_EXAMPLES = USE_CACHE_DOCS and os.environ.get("MLEAGUE_UPDATE_EXAMPLES", "1") != "0"
EXAMPLES_REF = "main"
CACHE_QUERIES = CACHE_DIR / "queries"
EXAMPLES_CHECKED_PATH = CACHE_DIR / "queries_last_checked.txt"
EXAMPLES_INTERVAL_S = int(os.environ.get("MLEAGUE_EXAMPLES_INTERVAL_S", 7 * 24 * 3600))
_examples_lock = threading.Lock()

SQL_TIMEOUT_S = 30
DEFAULT_ROWS = 100
MAX_ROWS = 1000

mcp = MCPServer(
    "m-league-db",
    instructions=(
        "M リーグ（プロ麻雀リーグ）の全試合データ（2018-19 シーズン以降の試合・局・打牌単位）を DuckDB で引けるサーバー。\n"
        "進め方: 1) 質問の解釈を決める（期間、ステージ、集計単位、連続記録をシーズンで区切るか、率を比べるときの試合数の下限）。"
        "2) search_query_examples で似たクエリ例を探す。"
        "3) 麻雀用語は get_doc('glossary') で列との対応を確かめ、選手名は find_player で正式表記にする。列は describe_table で確かめる。"
        "4) run_sql で実行する。5) 1 位の記録などは、該当期間の試合を 1 行ずつ並べて集計と一致するか確かめる。\n"
        "答え方: 結論を先に書き、表で示し、最後に数え方（解釈・試合数の下限・区切り方）とデータの最終試合日（database_info）を書く。\n"
        "注意: M リーグは数え役満なし（役満は agari_event.is_yakuman で判定）。試合時点のチームは game_player_result.team_id。"
        "トップ率などの定型指標は集計ビュー player_season_stage_stats にある。"
        "2025-26 シーズン以降は同じ時間帯に 2 卓あるので、試合は game_id で特定する。"
        "ツールが使えないときは推測で数字を答えない。"
    ),
)


# ---------------------------------------------------------------- DB
DOCS_EXCLUDE = {"db_changelog.md"}
_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe_child(parent: Path, name: str) -> Path | None:
    """zip から取ったファイル名を parent 直下のパスにする。外に出る名前や Windows で特別な意味を持つ名前は None。"""
    if not name or name in (".", "..") or name[-1] in ". " or _UNSAFE_NAME.search(name):
        return None
    path = parent / name
    if path.resolve().parent != parent.resolve():
        return None
    return path


def _extract_docs(z: zipfile.ZipFile, dest: Path, tag: str) -> Path | None:
    """リリース zip 直下の md を dest に展開する。DB_CHANGELOG.md は LLM に渡さないので除外する。"""
    dest.mkdir(parents=True, exist_ok=True)
    found = False
    for info in z.infolist():
        name = info.filename
        if info.is_dir() or name.casefold() in DOCS_EXCLUDE or not name.endswith(".md"):
            continue
        path = _safe_child(dest, name)
        if path is None:
            continue
        path.write_bytes(z.read(info))
        found = True
    if not found:
        return None
    (dest / ".tag").write_text(tag, encoding="utf-8")
    return dest


def _remove_path(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    elif path.exists():
        path.unlink()


def _replace_cache_docs(src: Path) -> None:
    """展開済みの文書をキャッシュへ差し替える。失敗したら元に戻す。"""
    dst = CACHE_DOCS
    old = src.parent / "docs.old"  # 同時実行しても衝突しないよう、展開先の隣に置く
    _remove_path(old)
    if dst.exists():
        dst.rename(old)
    try:
        src.rename(dst)
    except Exception:
        if old.exists() and not dst.exists():
            old.rename(dst)
        raise
    _remove_path(old)


def _download_latest() -> str:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with httpx.Client(follow_redirects=True, timeout=120) as c:
        rel = c.get(f"https://api.github.com/repos/{RELEASE_REPO}/releases/latest").json()
        tag = rel.get("tag_name", "unknown")
        url = next(a["browser_download_url"] for a in rel["assets"] if a["name"] == "duckdb.zip")
        data = c.get(url).content
    tmp_dir = Path(tempfile.mkdtemp(dir=CACHE_DIR, prefix=".download-"))
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            name = next(n for n in z.namelist() if n.endswith(".duckdb"))
            tmp_db = tmp_dir / "database.duckdb"
            tmp_db.write_bytes(z.read(name))
            tmp_docs = _extract_docs(z, tmp_dir / "docs", tag)
        if tmp_docs is not None:
            _replace_cache_docs(tmp_docs)
        tmp_db.replace(CACHE_DIR / "database.duckdb")  # atomic swap
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    TAG_PATH.write_text(tag, encoding="utf-8")
    return tag


def _latest_tag() -> str:
    with httpx.Client(follow_redirects=True, timeout=15) as c:
        return c.get(f"https://api.github.com/repos/{RELEASE_REPO}/releases/latest").json()["tag_name"]


def _maybe_update() -> bool:
    """前回の確認から UPDATE_INTERVAL_S 以上たっていれば、新しいリリースがあるか確かめて差し替える。
    差し替えたら True を返す。オフラインや GitHub の制限で失敗しても、手元の DB でそのまま動く。"""
    import time
    try:
        last = float(CHECKED_PATH.read_text()) if CHECKED_PATH.exists() else 0.0
    except ValueError:
        last = 0.0
    if time.time() - last < UPDATE_INTERVAL_S:
        return False
    with _update_lock:
        try:
            current = TAG_PATH.read_text(encoding="utf-8").strip() if TAG_PATH.exists() else None
            if _latest_tag() != current:
                _download_latest()
                return True
        except Exception as e:  # noqa: BLE001 - 更新の失敗で質問への回答を止めない
            logging.getLogger(__name__).warning("DB の更新確認に失敗しました（手元の DB を使います）: %s", e)
        finally:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            CHECKED_PATH.write_text(str(time.time()))
    return False


def _ensure_db() -> Path:
    if not DB_PATH.exists():
        if os.environ.get("MLEAGUE_DB"):
            raise FileNotFoundError(f"MLEAGUE_DB={DB_PATH} が見つかりません")
        _download_latest()
        CHECKED_PATH.write_text(str(__import__("time").time()))
        _maybe_update_examples(force=True)
    elif not os.environ.get("MLEAGUE_DB"):
        updated = _maybe_update()
        _maybe_update_examples(force=updated)
    return DB_PATH


# ---------------------------------------------------------------- query examples の取得
_EXAMPLE_FILES = ("meta.json", "query.sql")


def _cached_examples_sha() -> str | None:
    try:
        return (CACHE_QUERIES / ".sha").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _latest_examples_sha() -> str:
    """RELEASE_REPO の EXAMPLES_REF で queries/ を最後に変えたコミットの SHA を返す。"""
    with httpx.Client(follow_redirects=True, timeout=15) as c:
        res = c.get(f"https://api.github.com/repos/{RELEASE_REPO}/commits",
                    params={"sha": EXAMPLES_REF, "path": "queries", "per_page": 1})
        res.raise_for_status()
        sha = res.json()[0]["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError(f"コミットの SHA が不正です: {sha!r}")
    return sha


def _download_examples(sha: str) -> Path:
    """そのコミットの queries/*/{meta.json,query.sql} だけを CACHE_QUERIES に展開して差し替える。"""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError(f"コミットの SHA が不正です: {sha!r}")
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with httpx.Client(follow_redirects=True, timeout=60) as c:
        res = c.get(f"https://codeload.github.com/{RELEASE_REPO}/zip/{sha}")
        res.raise_for_status()
        data = res.content
    tmp_dir = Path(tempfile.mkdtemp(dir=CACHE_DIR, prefix=".download-"))
    try:
        dest = tmp_dir / "queries"
        dest.mkdir()
        count = 0
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for info in z.infolist():
                # <repo>-<sha>/queries/<name>/<file> の形だけを取る
                parts = info.filename.split("/")
                if info.is_dir() or len(parts) != 4 or parts[1] != "queries" or parts[3] not in _EXAMPLE_FILES:
                    continue
                folder = _safe_child(dest, parts[2])
                if folder is None:
                    continue
                folder.mkdir(exist_ok=True)
                (folder / parts[3]).write_bytes(z.read(info))
                count += 1
        if count == 0:
            raise ValueError("zip に queries/ がありません")
        (dest / ".sha").write_text(sha, encoding="utf-8")
        old = tmp_dir / "queries.old"
        if CACHE_QUERIES.exists():
            CACHE_QUERIES.rename(old)
        try:
            dest.rename(CACHE_QUERIES)
        except Exception:
            if old.exists() and not CACHE_QUERIES.exists():
                old.rename(CACHE_QUERIES)
            raise
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return CACHE_QUERIES


def _maybe_update_examples(force: bool = False) -> None:
    """クエリ例の新しい版があれば取得する。force でなければ EXAMPLES_INTERVAL_S ごとにだけ確かめる。
    失敗しても、手元のクエリ例（キャッシュか同梱版）でそのまま動く。"""
    import time
    if not USE_CACHE_EXAMPLES:
        return
    if not force:
        try:
            last = float(EXAMPLES_CHECKED_PATH.read_text()) if EXAMPLES_CHECKED_PATH.exists() else 0.0
        except ValueError:
            last = 0.0
        if time.time() - last < EXAMPLES_INTERVAL_S:
            return
    if not _examples_lock.acquire(blocking=False):  # 別スレッドが確認中なら待たない
        return
    try:
        sha = _latest_examples_sha()
        if sha != _cached_examples_sha():
            _download_examples(sha)
    except Exception as e:  # noqa: BLE001 - 更新の失敗で質問への回答を止めない
        logging.getLogger(__name__).warning("クエリ例の更新確認に失敗しました（手元のクエリ例を使います）: %s", e)
    finally:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            EXAMPLES_CHECKED_PATH.write_text(str(time.time()))
        finally:
            _examples_lock.release()


_connect_lock = threading.Lock()


def _connect() -> duckdb.DuckDBPyConnection:
    """読み取り専用・外部アクセス禁止で開き、設定を変えられないようにロックする。
    同じプロセスで同じ DB を開いた接続はインスタンスを共有し、ロックもインスタンスに残る。
    ツールは別スレッドで同時に呼ばれるので、ロック済みなら SET しない（ロック済みで SET すると失敗する）。"""
    path = str(_ensure_db())
    with _connect_lock:
        con = duckdb.connect(path, read_only=True, config={"enable_external_access": False})
        try:
            # fetchall で結果を読み切る（途中だと次の実行が Resource In Use で失敗する）
            if not con.execute("SELECT current_setting('lock_configuration')").fetchall()[0][0]:
                con.execute("SET lock_configuration = true")
        except Exception:
            con.close()
            raise
    return con


def _query(sql: str, max_rows: int) -> dict:
    con = _connect()
    timer = threading.Timer(SQL_TIMEOUT_S, con.interrupt)
    timer.start()
    try:
        rel = con.sql(sql)
        if rel is None:
            return {"error": "結果を返す SELECT 文を渡してください"}
        cols = rel.columns
        rows = rel.limit(max_rows + 1).fetchall()
        truncated = len(rows) > max_rows
        rows = rows[:max_rows]
        return {"columns": cols, "rows": [[_jsonable(v) for v in r] for r in rows], "row_count": len(rows), "truncated": truncated}
    except duckdb.InterruptException:
        return {"error": f"{SQL_TIMEOUT_S} 秒でタイムアウトしました。条件を絞るか集計を単純にしてください"}
    except duckdb.Error as e:
        return {"error": str(e)[:1500]}
    finally:
        timer.cancel()
        con.close()


def _jsonable(v):
    if isinstance(v, float):
        return round(v, 6)  # FLOAT 列の 11.199999809 のような誤差を消す
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    return str(v)


_READONLY = re.compile(r"^\s*(--[^\n]*\n\s*|/\*.*?\*/\s*)*(select|with|from|describe|show|summarize|pivot|unpivot|explain)\b", re.I | re.S)


# ---------------------------------------------------------------- docs & examples
def _cache_docs_dir() -> Path | None:
    """DB と同じリリースの文書がキャッシュにあれば返す。"""
    if not USE_CACHE_DOCS or not CACHE_DOCS.is_dir():
        return None
    try:
        tag = TAG_PATH.read_text(encoding="utf-8").strip()
        docs_tag = (CACHE_DOCS / ".tag").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not tag or tag != docs_tag:
        return None
    return CACHE_DOCS


DOC_FILES = {
    "glossary": ("GLOSSARY.md", "麻雀・M リーグ用語と DB の列の対応"),
    "mleague": ("MLEAGUE.md", "M リーグのルール（シーズン構成・得点計算）"),
    "tables": ("TABLE.duckdb.md", "全テーブルの詳細な説明（長い）"),
    "naming": ("DB_NAMING.md", "DB の命名規則"),
    "pai_format": ("PAI_FORMAT.md", "牌の表記"),
    "yaku_names": ("YAKU_NAMES.md", "役名一覧"),
}


def _doc_path(name: str) -> Path:
    rel = DOC_FILES[name][0]
    candidates = []
    cache = _cache_docs_dir()
    if cache is not None:
        candidates.append(cache / rel)
    candidates.append(BUNDLED_DOCS / rel)
    if name == "glossary":  # リポジトリ実行時は mcp-server/ にある
        candidates.append(HERE / rel)
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError(f"文書 {rel} が見つかりません")


def _table_sections() -> dict[str, str]:
    md = _doc_path("tables").read_text(encoding="utf-8")
    out = {}
    for m in re.finditer(r"^#{3,4} ([a-z_]+)（(.+?)）\n(.*?)(?=^#{2,4} |\Z)", md, re.M | re.S):
        out[m.group(1)] = f"### {m.group(1)}（{m.group(2)}）\n{m.group(3).strip()}"
    return out


def _load_examples(root: Path) -> dict[str, dict]:
    items = {}
    if not root.is_dir():
        return items
    for d in sorted(root.iterdir()):
        if not (d / "meta.json").exists() or not (d / "query.sql").exists():
            continue
        try:
            meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
            items[d.name] = {"name": d.name, "description": meta["description"], "plan": meta.get("plan", []),
                             "tables": meta.get("tables", []), "sql": (d / "query.sql").read_text(encoding="utf-8").strip()}
        except (OSError, ValueError, KeyError):
            continue
    return items


EXPLAIN_TIMEOUT_S = 5


def _explainable(examples: dict[str, dict]) -> set[str]:
    """手元の DB に対して EXPLAIN が通るクエリ例の名前を返す。存在しない列・テーブルを使うものを落とす。
    取得した SQL を実行しないよう、SELECT 1 文だけを EXPLAIN にかけ（複数文や EXPLAIN ANALYZE は外す）、時間も制限する。"""
    ok = set()
    con = _connect()
    try:
        for name, ex in examples.items():
            try:
                stmts = con.extract_statements(ex["sql"])
                if len(stmts) != 1 or stmts[0].type != duckdb.StatementType.SELECT:
                    continue
                timer = threading.Timer(EXPLAIN_TIMEOUT_S, con.interrupt)
                timer.start()
                try:
                    con.execute("EXPLAIN " + stmts[0].query).fetchall()
                finally:
                    timer.cancel()
                ok.add(name)
            except duckdb.Error:
                continue
    finally:
        con.close()
    return ok


_examples_memo: tuple[tuple, list[dict]] | None = None


def _examples() -> list[dict]:
    """クエリ例を返す。取得したキャッシュがあればその一覧を正とし、手元の DB で EXPLAIN が通る版を使う。
    通らないものは同梱版で代え、同梱版もなければ外す。キャッシュがなければ同梱版をそのまま使う。"""
    global _examples_memo
    bundled = _load_examples(BUNDLED_DOCS / "queries")
    if not USE_CACHE_EXAMPLES:
        return list(bundled.values())
    try:
        _ensure_db()  # DB とクエリ例の更新確認（間隔内なら何もしない）
    except Exception as e:  # noqa: BLE001 - DB を取れなくてもクエリ例は返す
        logging.getLogger(__name__).warning("DB を用意できませんでした（同梱のクエリ例を使います）: %s", e)
        return list(bundled.values())
    sha = _cached_examples_sha()
    if sha is None:
        return list(bundled.values())
    try:
        db_key = (str(DB_PATH), DB_PATH.stat().st_mtime_ns)
    except OSError:
        db_key = None
    key = (sha, db_key)
    if _examples_memo is not None and _examples_memo[0] == key:
        return _examples_memo[1]
    cached = _load_examples(CACHE_QUERIES)
    if not cached:
        return list(bundled.values())
    try:
        ok = _explainable(cached)
    except Exception as e:  # noqa: BLE001 - 検証できないときは同梱版に戻す
        logging.getLogger(__name__).warning("取得したクエリ例を検証できませんでした（同梱版を使います）: %s", e)
        return list(bundled.values())
    items = [cached[n] if n in ok else bundled[n] for n in sorted(cached) if n in ok or n in bundled]
    _examples_memo = (key, items)
    return items


SYNONYMS = {
    "トップ": "1着", "ラス": "4着", "ラス回避": "4着回避", "連帯": "連対", "振り込み": "放銃", "振込": "放銃",
    "和了": "あがり", "上がり": "あがり", "アガリ": "あがり", "テンパイ": "聴牌", "ノーテン": "不聴", "立直": "リーチ",
    "鳴き": "仕掛け", "副露": "仕掛け", "チーム成績": "チーム別", "選手": "プレイヤー", "個人": "プレイヤー",
}


def _normalize(s: str) -> str:
    for k, v in SYNONYMS.items():
        s = s.replace(k, v)
    return s


def _bigrams(s: str) -> set[str]:
    s = re.sub(r"\s+", "", s.lower())
    return {s[i:i + 2] for i in range(len(s) - 1)}


# ---------------------------------------------------------------- tools
@mcp.tool()
def run_sql(sql: str, max_rows: int = DEFAULT_ROWS) -> dict:
    """M リーグ DB（DuckDB）に読み取り専用の SQL を実行する。

    SELECT / WITH / DESCRIBE / SUMMARIZE などの参照系のみ。外部ファイルの読み込みは禁止、30 秒でタイムアウト。
    max_rows は 1〜1000（既定 100）。結果は {columns, rows, row_count, truncated} か {error}。
    """
    if not _READONLY.match(sql):
        raise ToolError("参照系の SQL（SELECT / WITH / DESCRIBE など）だけが実行できます")
    res = _query(sql, max(1, min(int(max_rows), MAX_ROWS)))
    if "error" in res:
        raise ToolError(res["error"])
    return res


@mcp.tool()
def list_tables() -> list[dict]:
    """テーブルとビューの一覧を、日本語の説明と行数つきで返す。"""
    sections = _table_sections()
    res = _query("SELECT table_name, table_type FROM information_schema.tables WHERE table_schema = 'main' ORDER BY table_name", 500)
    out = []
    for name, ttype in res.get("rows", []):
        title = re.search(r"（(.+?)）", sections.get(name, "")) if name in sections else None
        out.append({"name": name, "type": "view" if ttype == "VIEW" else "table", "description": title.group(1) if title else ""})
    return out


@mcp.tool()
def describe_table(table: str) -> dict:
    """テーブルの列（型）と、TABLE.duckdb.md にある説明・注意書きを返す。"""
    if not re.fullmatch(r"[a-z_]+", table):
        raise ToolError("テーブル名が不正です")
    cols = _query(f"SELECT column_name, data_type, is_nullable FROM information_schema.columns WHERE table_name = '{table}' ORDER BY ordinal_position", 500)
    if not cols.get("rows"):
        raise ToolError(f"テーブル {table} はありません。list_tables で確認してください")
    return {"table": table, "columns": [dict(zip(["name", "type", "nullable"], r)) for r in cols["rows"]],
            "doc": _table_sections().get(table, "")}


@mcp.tool()
def search_query_examples(query: str, limit: int = 3, include_sql: bool = True) -> list[dict]:
    """queries/ にある検証済みのクエリ例から、質問に近いものを探す。

    似た集計（連続記録、リーチ率、シャンテン数など）の書き方・定義を確認するのに使う。
    """
    q = _bigrams(_normalize(query))
    scored = []
    for ex in _examples():
        text = ex["description"] + " " + " ".join(ex["plan"])
        b = _bigrams(_normalize(text))
        score = len(q & b) / (len(q) or 1)
        scored.append((score, ex))
    scored.sort(key=lambda x: -x[0])
    out = []
    for score, ex in scored[: max(1, min(limit, 10))]:
        item = {"name": ex["name"], "description": ex["description"], "plan": ex["plan"], "tables": ex["tables"], "score": round(score, 3)}
        if include_sql:
            item["sql"] = ex["sql"]
        out.append(item)
    return out


@mcp.tool()
def find_player(name: str) -> list[dict]:
    """選手を名前・ふりがなの部分一致で探し、所属チームの履歴も返す。表記ゆれや読みからの検索に使う。"""
    like = "%" + name.replace("'", "''").replace(" ", "").replace("　", "") + "%"
    res = _query(f"""
        SELECT p.id, p.name, p.name_furigana, p.joined_season_year,
               list(t.name || ' (' || pt.joined_season_year || '-' || CASE WHEN pt.left_season_year IS NULL OR pt.left_season_year >= 9999 THEN '現在' ELSE CAST(pt.left_season_year AS VARCHAR) END || ')' ORDER BY pt.joined_season_year) AS teams
        FROM player p
        LEFT JOIN player_team pt ON pt.player_id = p.id
        LEFT JOIN team t ON t.id = pt.team_id
        WHERE replace(p.name, ' ', '') LIKE '{like}' OR p.name_furigana LIKE '{like}'
        GROUP BY ALL ORDER BY p.id""", 50)
    if "error" in res:
        raise ToolError(res["error"])
    return [dict(zip(["id", "name", "furigana", "joined_season_year", "teams"], r)) for r in res["rows"]]


@mcp.tool()
def get_doc(name: str) -> str:
    """参考文書を返す。name: glossary（用語と列の対応）, mleague（ルール）, tables（全テーブル説明・長い）,
    naming, pai_format（牌の表記）, yaku_names（役名）。"""
    if name not in DOC_FILES:
        return "name は次のいずれか: " + ", ".join(f"{k}（{v[1]}）" for k, v in DOC_FILES.items())
    try:
        return _doc_path(name).read_text(encoding="utf-8")
    except FileNotFoundError as e:
        return str(e)


@mcp.tool()
def database_info() -> dict:
    """使っている DB ファイル・リリースのタグ・データの期間（最新の試合日）を返す。"""
    path = _ensure_db()
    res = _query("SELECT min(date), max(date), count(*) FROM game", 1)
    lo, hi, n = res["rows"][0] if res.get("rows") else (None, None, None)
    return {"db_path": str(path), "release_tag": TAG_PATH.read_text(encoding="utf-8").strip() if TAG_PATH.exists() else "unknown",
            "first_game": lo, "latest_game": hi, "games": n, "size_mb": round(path.stat().st_size / 1e6, 1)}


@mcp.tool()
def update_database() -> dict:
    """GitHub Releases から最新の DuckDB 版を取得して差し替える（毎日更新される）。MLEAGUE_DB 指定時は使えない。"""
    if os.environ.get("MLEAGUE_DB"):
        return {"error": "MLEAGUE_DB で DB を指定しているため更新しません"}
    before = TAG_PATH.read_text(encoding="utf-8").strip() if TAG_PATH.exists() else None
    tag = _download_latest()
    _maybe_update_examples(force=True)
    return {"previous_tag": before, "current_tag": tag, "updated": before != tag}


# ---------------------------------------------------------------- resources
@mcp.resource("mleague://docs/{name}")
def doc_resource(name: str) -> str:
    """参考文書（get_doc と同じ内容）。"""
    return get_doc(name)


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="M リーグ DB の MCP サーバー")
    ap.add_argument("--http", action="store_true", help="stdio ではなく Streamable HTTP で待ち受ける（ChatGPT などリモート接続用）")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--allowed-host", action="append", default=[],
                    help="受け付ける Host ヘッダー（トンネルのホスト名など）。複数指定可")
    a = ap.parse_args()
    if not a.http:
        mcp.run(transport="stdio")
        return
    from mcp.server.transport_security import TransportSecuritySettings

    hosts = ["127.0.0.1", f"127.0.0.1:{a.port}", "localhost", f"localhost:{a.port}", *a.allowed_host]
    mcp.run(
        transport="streamable-http",
        host="127.0.0.1",  # 外部公開はトンネル経由のみ
        port=a.port,
        streamable_http_path="/mcp",
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts),
    )


if __name__ == "__main__":
    main()
