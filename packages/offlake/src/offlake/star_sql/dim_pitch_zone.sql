-- One row per pitch zone, and one more for "Unknown".
SELECT pitch_zone_id,
       zone_code,
       name,
       x_min, x_max, y_min, y_max,
       -- Only these three can be the primary zone of an action.
       zone_code IN ('DEFENSIVE_THIRD', 'MIDDLE_THIRD', 'FINAL_THIRD') AS is_third
FROM pitch_zone

UNION ALL

SELECT -1, 'UNKNOWN', 'Unknown', NULL, NULL, NULL, NULL, FALSE

ORDER BY pitch_zone_id
