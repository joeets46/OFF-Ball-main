-- One row per kind of off-ball action.
SELECT off_ball_action_type_id,
       type_code,
       name,
       phase                -- in_possession or out_of_possession
FROM off_ball_action_type
ORDER BY off_ball_action_type_id
