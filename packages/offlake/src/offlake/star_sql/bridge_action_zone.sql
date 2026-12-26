-- One row per action and zone: every zone an action touched, not only the
-- primary one.
SELECT z.off_ball_action_id,
       z.pitch_zone_id,
       p.pitch_zone_id IS NOT NULL AS is_primary
FROM off_ball_action_zone z
LEFT JOIN primary_zone p ON p.off_ball_action_id = z.off_ball_action_id
                        AND p.pitch_zone_id = z.pitch_zone_id
ORDER BY z.off_ball_action_id, z.pitch_zone_id
