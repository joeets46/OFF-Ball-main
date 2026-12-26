-- One row per player. Team and shirt number can change from match to match, so
-- they are in the fact table.
SELECT player_id,
       display_name,
       hudl_player_id,
       sfsf_person_id_external
FROM player
ORDER BY player_id
