#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["duckdb>=2.0.1"]
# ///
"""データベース（DuckDB 版）から、天鳳の牌譜ビューアで開ける URL を作る。

usage:
  uv run tools/export_tenhou6.py                                    # 全シーズン
  uv run tools/export_tenhou6.py --season 2026-27                   # シーズンを指定
  uv run tools/export_tenhou6.py --game-id 2026-27-regular-060-A1   # 試合を指定
  uv run tools/export_tenhou6.py --json-only                        # 天鳳形式の JSON だけを出力
  uv run tools/export_tenhou6.py --out tenhou6                      # 標準出力ではなくファイルに書く

標準出力には 1 局を 1 行で書く。URL の行は「<試合 ID><タブ><局>-<本場><タブ><URL>」、JSON の行は JSON だけ。
--out を付けると、URL は 1 試合ごとに <出力先>/<シーズン>/<試合 ID>.txt に、
JSON は 1 局ごとに <出力先>/<シーズン>/<試合 ID>-<局>-<本場>.json に書く。
"""

import argparse
import json
import os
import re
import sys
from collections import defaultdict
from collections.abc import Iterator
from itertools import groupby
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

import duckdb

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "database.duckdb"

TENHOU_URL = "https://tenhou.net/5/#json="
INITIAL_SCORE = 25000
STAGE_NAMES = {
    "regular": "レギュラーシーズン",
    "semifinal": "セミファイナルシリーズ",
    "final": "ファイナルシリーズ",
}

# 天鳳形式の牌番号。赤 5 はデータベースでは 0m, 0p, 0s
SUIT_BASE = {"m": 10, "p": 20, "s": 30, "z": 40}
RED_FIVE = {"m": 51, "p": 52, "s": 53}
TSUMOGIRI = 60


# ---------------------------------------------------------------- 牌と面子
def tile_number(tile: str) -> int:
    digit, suit = tile
    return RED_FIVE[suit] if digit == "0" else SUIT_BASE[suit] + int(digit)


def parse_block(block: str) -> list[tuple[int, bool]]:
    """面子を (牌番号, 横向きか) の並びにする。"5s-5s0s" と "0-5-55p" のどちらの書き方も読む。"""
    tiles = []
    for digits, suit in re.findall(r"((?:-?\d)+)([mpsz])", block):
        for side, digit in re.findall(r"(-?)(\d)", digits):
            tiles.append((tile_number(digit + suit), side == "-"))
    return tiles


def format_block(tiles: list[tuple[int, bool]], mark: str) -> str:
    """横向きの牌の前に鳴きの種類を表す文字を付けてつなげる。"""
    return "".join(f"{mark if side else ''}{n}" for n, side in tiles)


def format_chi(block: str) -> str:
    return format_block(parse_block(block), "c")


def format_pon(block: str, mark: str = "p") -> str:
    """ポンと大明槓。鳴いた牌の位置は誰から鳴いたかを表すので動かさず、残りは赤 5 を先に書く。"""
    tiles = parse_block(block)
    rest = iter(sorted((t for t in tiles if not t[1]), reverse=True))
    return format_block([t if t[1] else next(rest) for t in tiles], mark)


def format_daiminkan(block: str) -> str:
    return format_pon(block, "m")


def format_shominkan(block: str) -> str:
    """加槓。横向きの 2 枚のうち先にあるのが加えた牌で、天鳳形式では末尾に書く。"""
    tiles = parse_block(block)
    added = tiles.pop(next(i for i, (_, side) in enumerate(tiles) if side))
    return format_block([*tiles, (added[0], False)], "k")


def format_ankan(tile: str) -> str:
    n = tile_number(tile)
    first = n
    # 5 を 4 枚使うので、赤 5 が必ず 1 枚入る
    if tile[0] in "05" and tile[1] in RED_FIVE:
        n = SUIT_BASE[tile[1]] + 5
        first = RED_FIVE[tile[1]]
    return f"{first}{n}{n}a{n}"


# ---------------------------------------------------------------- 点数
def format_agari_points(
    *, fu: int, han: int, is_yakuman: bool, is_ron: bool, is_oya: bool, points: int
) -> str:
    """「40符2飜2600点」「満貫2000-4000点」のような点数の説明を作る。"""
    base = fu * 2 ** (han + 2)
    if is_yakuman:
        # 役満の複合は、和了点から倍数を含めて逆算する
        label, base = "役満", points // (6 if is_oya else 4)
    elif han >= 11:
        label, base = "三倍満", 6000  # M リーグに数え役満はない
    elif han >= 8:
        label, base = "倍満", 4000
    elif han >= 6:
        label, base = "跳満", 3000
    elif han == 5 or base >= 2000 or (fu, han) == (30, 4):
        label, base = "満貫", 2000
    else:
        label = f"{fu}符{han}飜"
        if base == 1920:  # 60符3飜。M リーグは 30符4飜と同じく満貫の点数に切り上げる
            base = 2000

    def pay(times: int) -> int:
        return -(-base * times // 100) * 100

    if is_ron:
        text, total = f"{pay(6 if is_oya else 4)}", pay(6 if is_oya else 4)
    elif is_oya:
        text, total = f"{pay(2)}", pay(2) * 3
    else:
        text, total = f"{pay(1)}-{pay(2)}", pay(1) * 2 + pay(2)
    if total != points:
        raise ValueError(f"点数の説明 {label}{text}点 が和了点 {points} と合いません")
    return f"{label}{text}点"


# ---------------------------------------------------------------- データベース
DRAWS_SQL = """
    SELECT e.kyoku_id, e.event_order, x.actor_player_id, 'draw' AS kind, x.tile AS value
      FROM draw_event x JOIN target_event e ON e.id = x.event_id
    UNION ALL
    SELECT e.kyoku_id, e.event_order, x.actor_player_id, 'pon', x.block
      FROM pon_event x JOIN target_event e ON e.id = x.event_id
    UNION ALL
    SELECT e.kyoku_id, e.event_order, x.actor_player_id, 'chi', x.block
      FROM chi_event x JOIN target_event e ON e.id = x.event_id
    UNION ALL
    SELECT e.kyoku_id, e.event_order, x.actor_player_id, 'daiminkan', x.block
      FROM daiminkan_event x JOIN target_event e ON e.id = x.event_id
    ORDER BY 1, 2
"""
DISCARDS_SQL = """
    SELECT e.kyoku_id, e.event_order, x.actor_player_id, 'discard' AS kind, x.tile AS value,
           x.is_tsumogiri, x.is_reach_declaration
      FROM discard_event x JOIN target_event e ON e.id = x.event_id
    UNION ALL
    SELECT e.kyoku_id, e.event_order, x.actor_player_id, 'shominkan', x.block, 0, 0
      FROM shominkan_event x JOIN target_event e ON e.id = x.event_id
    UNION ALL
    SELECT e.kyoku_id, e.event_order, x.actor_player_id, 'ankan', x.tile, 0, 0
      FROM ankan_event x JOIN target_event e ON e.id = x.event_id
    ORDER BY 1, 2
"""
DRAW_FORMATS = {
    "draw": tile_number,
    "pon": format_pon,
    "chi": format_chi,
    "daiminkan": format_daiminkan,
}
CALL_DISCARD_FORMATS = {"shominkan": format_shominkan, "ankan": format_ankan}


def season_name(start_year: int) -> str:
    return f"{start_year}-{(start_year + 1) % 100:02d}"


def public_game_id(official_id: str, start_year: int, stage: str) -> str:
    """試合 ID（2026-27-regular-060-A1）を作る。

    <シーズン>-<ステージ>-<ステージ内の日番号>-<卓><その日の試合番号>。m-league.konoui.dev の試合 ID と同じ。
    日番号と卓はデータベースに列がないため、公式の ID（L001_S025_0060_01A）から取り出す。
    """
    m = re.fullmatch(r"L\d+_S\d+_(\d+)_(\d+)([A-Z])", official_id)
    if not m:
        raise ValueError(f"公式の試合 ID を読めません: {official_id}")
    return f"{season_name(start_year)}-{stage}-{int(m[1]):03d}-{m[3]}{int(m[2])}"


class Target(NamedTuple):
    """出力する範囲。None は絞り込まない。"""

    start_year: int | None = None
    stage: str | None = None
    official_id_suffix: str | None = None  # 公式の ID のうち、日番号から後ろ（_0060_01A）


def season_start_year(value: str) -> int:
    """--season の値（2026-27）を開始年にする。"""
    m = re.fullmatch(r"(\d{4})-\d{2}", value)
    if not m or season_name(int(m[1])) != value:
        raise argparse.ArgumentTypeError(f"{value} はシーズンとして読めません（例: 2026-27）")
    return int(m[1])


def season_target(value: str) -> Target:
    return Target(season_start_year(value))


def game_target(value: str) -> Target:
    """--game-id の値（2026-27-regular-060-A1）を読む。public_game_id の逆。"""
    m = re.fullmatch(r"(\d{4}-\d{2})-([a-z]+)-(\d{3,})-([A-Z])(\d+)", value)
    if not m or m[2] not in STAGE_NAMES:
        raise argparse.ArgumentTypeError(f"{value} は試合 ID として読めません（例: 2026-27-regular-060-A1）")
    return Target(season_start_year(m[1]), m[2], f"_{int(m[3]):04d}_{int(m[5]):02d}{m[4]}")


TARGET_SQL = """
    ($start_year IS NULL OR l.start_year = $start_year)
    AND ($stage IS NULL OR s.stage = $stage)
    AND ($official_id_suffix IS NULL OR ends_with(g.m_league_game_id, $official_id_suffix))
"""


def find_seasons(con: duckdb.DuckDBPyConnection, target: Target) -> list[int]:
    """対象の試合があるシーズンの開始年。牌譜のない試合は数えない。"""
    rows = con.execute(
        f"""
        SELECT DISTINCT l.start_year
          FROM game g
          JOIN season_stage s ON s.id = g.season_stage_id
          JOIN league_season l ON l.id = s.league_season_id
         WHERE EXISTS (SELECT 1 FROM kyoku k WHERE k.game_id = g.id)
           AND {TARGET_SQL}
         ORDER BY 1
        """,
        target._asdict(),
    ).fetchall()
    return [year for (year,) in rows]


def export_season(con: duckdb.DuckDBPyConnection, target: Target) -> Iterator[tuple[str, str, dict]]:
    """1 シーズン分（試合を指定したときは 1 試合分）の (試合 ID, 局と本場, 天鳳形式の牌譜) を、試合と局の順に返す。"""
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE target_kyoku AS
        SELECT k.*, l.start_year, g.m_league_game_id, g.date, g.day_game_number, s.stage
          FROM kyoku k
          JOIN game g ON g.id = k.game_id
          JOIN season_stage s ON s.id = g.season_stage_id
          JOIN league_season l ON l.id = s.league_season_id
         WHERE {TARGET_SQL}
        """,
        target._asdict(),
    )
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE target_event AS
        SELECT e.* FROM event e SEMI JOIN target_kyoku k ON k.id = e.kyoku_id
        """
    )

    # 局ごとの (プレイヤー, 名前, 自風, 局の終了時の点数)
    results = defaultdict(list)
    for kyoku, *row in con.execute(
        """
        SELECT r.kyoku_id, r.player_id, p.name, r.player_wind, r.score
          FROM kyoku_player_result r
          JOIN target_kyoku k ON k.id = r.kyoku_id
          JOIN player p ON p.id = r.player_id
        """
    ).fetchall():
        results[kyoku].append(row)

    haipai = {
        (kyoku, player): [tile_number(t) for t in hand]
        for kyoku, player, hand in con.execute(
            "SELECT e.kyoku_id, x.actor_player_id, x.hand"
            " FROM haipai_event x JOIN target_event e ON e.id = x.event_id"
        ).fetchall()
    }

    draws = defaultdict(list)
    for kyoku, _, player, kind, value in con.execute(DRAWS_SQL).fetchall():
        draws[kyoku, player].append(DRAW_FORMATS[kind](value))

    discards = defaultdict(list)
    for kyoku, _, player, kind, value, is_tsumogiri, is_reach in con.execute(DISCARDS_SQL).fetchall():
        if kind in CALL_DISCARD_FORMATS:
            entry = CALL_DISCARD_FORMATS[kind](value)
        else:
            entry = TSUMOGIRI if is_tsumogiri else tile_number(value)
        discards[kyoku, player].append(f"r{entry}" if is_reach else entry)

    indicators = {"omote": defaultdict(list), "ura": defaultdict(list)}
    for kyoku, dora_type, tile in con.execute(
        "SELECT e.kyoku_id, x.dora_type, x.dora_indicator_tile"
        " FROM dora_indicator_event x JOIN target_event e ON e.id = x.event_id"
        " ORDER BY e.kyoku_id, e.event_order"
    ).fetchall():
        indicators[dora_type][kyoku].append(tile_number(tile))

    reached = set(
        con.execute(
            "SELECT e.kyoku_id, x.actor_player_id"
            " FROM reach_event x JOIN target_event e ON e.id = x.event_id WHERE x.is_accepted = 1"
        ).fetchall()
    )
    agari = {
        kyoku: row
        for kyoku, *row in con.execute(
            "SELECT e.kyoku_id, x.actor_player_id, x.target_player_id, x.fu, x.han, x.is_yakuman, x.agari_points"
            " FROM agari_event x JOIN target_event e ON e.id = x.event_id"
        ).fetchall()
    }

    current_game = None
    players, names, scores = [], [], {}
    for kyoku, start_year, game, date, game_number, stage, round_, honba, kyotaku, oya in con.execute(
        """
        SELECT id, start_year, m_league_game_id, date, day_game_number, stage, round, honba_count, kyotaku_count, oya_player_id
          FROM target_kyoku
         ORDER BY m_league_game_id, round, honba_count
        """
    ).fetchall():
        if game != current_game:
            # 東 1 局の自風の順が、起家からの並びになる
            current_game = game
            seats = sorted(results[kyoku], key=lambda r: r[2])
            players = [player for player, *_ in seats]
            names = [name for _, name, *_ in seats]
            scores = dict.fromkeys(players, INITIAL_SCORE)

        start = scores
        scores = {player: score for player, _, _, score in results[kyoku]}
        game_id, round_id = public_game_id(game, start_year, stage), f"{round_}-{honba}"
        if missing := [n for p, n in zip(players, names) if (kyoku, p) not in haipai]:
            print(f"{game_id}-{round_id}: 配牌が 13 枚ないため飛ばします（{', '.join(missing)}）", file=sys.stderr)
            continue

        deltas = [scores[p] - start[p] for p in players]
        outcome = ["流局", deltas]
        if kyoku in agari:
            winner, loser, fu, han, is_yakuman, points = agari[kyoku]
            seat = players.index(winner)
            # 和了者が出したリーチ棒は戻ってくるので、点数の移動に含めない
            if (kyoku, winner) in reached:
                deltas[seat] += 1000
            text = format_agari_points(
                fu=fu,
                han=han,
                is_yakuman=bool(is_yakuman),
                is_ron=loser is not None,
                is_oya=winner == oya,
                points=points,
            )
            outcome = ["和了", deltas, [seat, seat if loser is None else players.index(loser), seat, text]]

        wind, number = int(round_[0]), int(round_[2])  # 2z3 は南 3 局
        log = [
            [(wind - 1) * 4 + number - 1, honba, kyotaku],
            [start[p] for p in players],
            indicators["omote"][kyoku],
            indicators["ura"][kyoku],
        ]
        for player in players:
            log += [haipai[kyoku, player], draws[kyoku, player], discards[kyoku, player]]
        log.append(outcome)

        _, month, day = (int(v) for v in date.split("-"))
        round_name = f"{'東南西北'[wind - 1]}{'１２３４'[number - 1]}局{honba}本場"
        yield game_id, round_id, {
            "title": [
                f"Mリーグ/{start_year}{STAGE_NAMES[stage]}/{month}月{day}日",
                f"第{game_number}試合/{round_name}",
            ],
            "name": names,
            "rule": {"aka": 1},
            "log": [log],
        }


# ---------------------------------------------------------------- 出力
def compact_json(paifu: dict) -> str:
    return json.dumps(paifu, ensure_ascii=False, separators=(",", ":"))


def url_line(game_id: str, round_id: str, paifu: dict) -> str:
    # safe は JavaScript の encodeURIComponent と同じ
    return f"{game_id}\t{round_id}\t{TENHOU_URL}{quote(compact_json(paifu), safe="!~*'()")}\n"


def print_rounds(rounds: Iterator[tuple[str, str, dict]], as_json: bool) -> None:
    for game_id, round_id, paifu in rounds:
        sys.stdout.write(f"{compact_json(paifu)}\n" if as_json else url_line(game_id, round_id, paifu))


def write_files(rounds: Iterator[tuple[str, str, dict]], as_json: bool, out_dir: Path) -> int:
    """URL は 1 試合、JSON は 1 局を 1 ファイルにして書き、局の数を返す。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    count = 0
    for game_id, group in groupby(rounds, key=lambda r: r[0]):
        game_rounds = list(group)
        count += len(game_rounds)
        if as_json:
            for _, round_id, paifu in game_rounds:
                text = json.dumps(paifu, ensure_ascii=False, indent=2)
                (out_dir / f"{game_id}-{round_id}.json").write_text(text, encoding="utf-8")
        else:
            text = "".join(url_line(*r) for r in game_rounds)
            (out_dir / f"{game_id}.txt").write_text(text, encoding="utf-8")
    return count


# ---------------------------------------------------------------- CLI
def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False
    )
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--season", dest="target", type=season_target, metavar="YYYY-YY", help="対象のシーズン（例: 2026-27）。省略時は全シーズン")
    group.add_argument("--game-id", dest="target", type=game_target, metavar="ID", help="対象の試合（例: 2026-27-regular-060-A1）")
    ap.add_argument("--json-only", action="store_true", help="URL ではなく、天鳳形式の JSON だけを出力する")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB, help="DuckDB 版のデータベース（既定: リポジトリ直下の database.duckdb）")
    ap.add_argument("--out", type=Path, metavar="DIR", help="標準出力ではなく、このディレクトリのファイルに書く")
    args = ap.parse_args()

    if not args.db.is_file():
        ap.error(f"{args.db} がありません。リリースの duckdb.zip を展開して置くか、--db で指定してください")

    sys.stdout.reconfigure(encoding="utf-8")
    target = args.target or Target()
    count = 0
    with duckdb.connect(str(args.db), read_only=True) as con:
        seasons = find_seasons(con, target)
        if not seasons:
            print("対象の試合がデータベースにありません", file=sys.stderr)
            return 1
        for start_year in seasons:
            rounds = export_season(con, target._replace(start_year=start_year))
            if args.out:
                count += write_files(rounds, args.json_only, args.out / season_name(start_year))
            else:
                print_rounds(rounds, args.json_only)
    if args.out:
        print(f"{count} 局を {args.out} に書き出しました")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:  # head などが先に読み終えた
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
