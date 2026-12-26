-- One row per off-ball action. Every join is a LEFT JOIN: an action stays even
-- when the other table has nothing for it.
SELECT a.off_ball_action_id,

       -- Keys to the dimensions
       a.match_id,
       a.player_id,
       a.off_ball_action_type_id,
       coalesce(z.pitch_zone_id, -1) AS primary_zone_id,             -- -1 is Unknown
       CAST(strftime(m.kickoff_at, '%Y%m%d') AS INTEGER) AS date_key,

       -- The player's team in this match
       s.team_side,
       CASE s.team_side WHEN 'H' THEN m.home_team_name
                        WHEN 'A' THEN m.away_team_name END AS team_name,
       s.shirt_number,
       s.is_starter,
       s.is_goalkeeper,

       -- How it was found, and what it led to
       a.detection_method,
       a.detection_model_version,
       a.detection_confidence,
       a.led_to_hudl_instance_id,

       -- When it happened: empty when an analyst coded it, without frames
       first.period,
       first.period_clock_ms AS start_clock_ms,
       CAST((last.frame_number - first.frame_number) / c.frames_per_second
            AS DECIMAL(9, 3)) AS duration_s

FROM off_ball_action a
LEFT JOIN match m        ON m.match_id = a.match_id
LEFT JOIN match_squad s  ON s.match_id = a.match_id AND s.player_id = a.player_id
LEFT JOIN primary_zone z ON z.off_ball_action_id = a.off_ball_action_id
LEFT JOIN frame first    ON first.frame_id = a.start_frame_id
LEFT JOIN frame last     ON last.frame_id = a.end_frame_id
LEFT JOIN capture c      ON c.capture_id = first.capture_id
ORDER BY a.off_ball_action_id
