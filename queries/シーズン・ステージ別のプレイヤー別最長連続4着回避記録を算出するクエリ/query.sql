-- 選手の出場試合をシーズン・ステージごとに取得する。
WITH games AS (
    SELECT s.start_year, st.stage, g.season_stage_id, r.player_id,
           g.id AS game_id, g.date AS game_date, g.day_game_number, r.rank
    FROM game_player_result AS r
    JOIN game AS g ON g.id = r.game_id
    JOIN season_stage AS st ON st.id = g.season_stage_id
    JOIN league_season AS s ON s.id = st.league_season_id
),
-- 選手本人の出場順で、4着のたびに連続記録を区切る。
numbered AS (
    SELECT *,
           SUM(CASE WHEN rank = 4 THEN 1 ELSE 0 END) OVER (
               PARTITION BY season_stage_id, player_id
               ORDER BY game_date, day_game_number, game_id
               ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
           ) AS streak_id
    FROM games
),
-- 4着を除いて各区間の長さと達成期間を求める。
streaks AS (
    SELECT start_year, stage, season_stage_id, player_id, streak_id,
           COUNT(*) AS games, MIN(game_date) AS first_date, MAX(game_date) AS last_date
    FROM numbered
    WHERE rank BETWEEN 1 AND 3
    GROUP BY start_year, stage, season_stage_id, player_id, streak_id
),
-- 同じ長さの場合は先に達成した記録を採用する。
best AS (
    SELECT *, ROW_NUMBER() OVER (
        PARTITION BY season_stage_id, player_id ORDER BY games DESC, streak_id
    ) AS choice
    FROM streaks
)
SELECT b.start_year AS シーズン年, b.stage AS ステージ, RANK() OVER (
           PARTITION BY b.season_stage_id ORDER BY b.games DESC
       ) AS 記録順位, p.name AS プレイヤー名, b.games AS 連続4着回避回数,
       b.first_date AS 記録開始日, b.last_date AS 記録終了日
FROM best AS b JOIN player AS p ON p.id = b.player_id
WHERE b.choice = 1
ORDER BY b.start_year DESC, b.season_stage_id, 記録順位, p.id;
