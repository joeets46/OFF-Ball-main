-- One row per match.
SELECT match_id,
       hudl_game_id,
       tm_axs_event_code,
       kickoff_at,          -- UTC
       home_team_name,
       away_team_name,
       pitch_length_m,
       pitch_width_m
FROM match
ORDER BY match_id
