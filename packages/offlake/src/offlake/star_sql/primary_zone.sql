-- A helper, not a star table: the third of the pitch where each action started.
-- An action is missing here when that is not known.
WITH thirds AS (
    -- The thirds each action touched, and when. Other zones are left out.
    SELECT z.off_ball_action_id,
           z.pitch_zone_id,
           f.frame_number      -- empty when an analyst coded the action
    FROM off_ball_action_zone z
    JOIN dim_pitch_zone p ON p.pitch_zone_id = z.pitch_zone_id AND p.is_third
    LEFT JOIN frame f ON f.frame_id = z.entered_frame_id
),
ranked AS (
    SELECT off_ball_action_id,
           pitch_zone_id,
           row_number() OVER (PARTITION BY off_ball_action_id
                              ORDER BY frame_number, pitch_zone_id) AS place,
           count(*)            OVER (PARTITION BY off_ball_action_id) AS touched,
           count(frame_number) OVER (PARTITION BY off_ball_action_id) AS with_a_time
    FROM thirds
)
SELECT off_ball_action_id, pitch_zone_id
FROM ranked
WHERE place = 1
  -- With several thirds, the first one is known only if all have a time.
  AND (touched = 1 OR with_a_time = touched)
