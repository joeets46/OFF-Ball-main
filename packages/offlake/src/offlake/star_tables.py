"""The star schema: one fact table, one bridge table and five dimensions.

Each table has a query of the same name in ``star_sql``. The columns are listed
here, with their types, so that a query cannot change them by accident.
"""

from __future__ import annotations

from dataclasses import dataclass

import pyarrow as pa

from .typemap import LakeType, lake_type

#: The zone of an action whose starting third is not known. Its row in
#: ``dim_pitch_zone`` keeps such actions in every join.
UNKNOWN_ZONE = -1

_BIGINT, _INT, _SMALLINT = lake_type("bigint"), lake_type("integer"), lake_type("smallint")
_TEXT, _BOOLEAN = lake_type("text"), lake_type("boolean")
_TIMESTAMP = lake_type("timestamp with time zone")
_SIZE = lake_type("numeric(5,2)")  # metres, or percent of the pitch
_CONFIDENCE = lake_type("numeric(4,3)")
# Not in typemap: no tracking column is a DATE.
_DATE = LakeType(pa.date32(), "date")


@dataclass(frozen=True)
class StarTable:
    name: str
    key: tuple[str, ...]
    columns: tuple[tuple[str, LakeType], ...]
    #: Column to the table whose key it must exist in.
    references: tuple[tuple[str, str], ...] = ()

    @property
    def arrow_schema(self) -> pa.Schema:
        return pa.schema([(name, kind.arrow) for name, kind in self.columns])


#: The raw columns that the queries use, in source order. Nothing else is read.
RAW_COLUMNS: dict[str, tuple[tuple[str, LakeType], ...]] = {
    "match": (
        ("match_id", _BIGINT), ("hudl_game_id", _TEXT), ("tm_axs_event_code", _TEXT),
        ("kickoff_at", _TIMESTAMP), ("home_team_name", _TEXT), ("away_team_name", _TEXT),
        ("pitch_length_m", _SIZE), ("pitch_width_m", _SIZE)),
    "player": (
        ("player_id", _BIGINT), ("display_name", _TEXT), ("hudl_player_id", _TEXT),
        ("sfsf_person_id_external", _TEXT)),
    "match_squad": (
        ("match_id", _BIGINT), ("player_id", _BIGINT), ("team_side", _TEXT),
        ("shirt_number", _SMALLINT), ("is_starter", _BOOLEAN), ("is_goalkeeper", _BOOLEAN)),
    "off_ball_action_type": (
        ("off_ball_action_type_id", _SMALLINT), ("type_code", _TEXT), ("name", _TEXT),
        ("phase", _TEXT)),
    "pitch_zone": (
        ("pitch_zone_id", _SMALLINT), ("zone_code", _TEXT), ("name", _TEXT),
        ("x_min", _SIZE), ("x_max", _SIZE), ("y_min", _SIZE), ("y_max", _SIZE)),
    "capture": (
        ("capture_id", _BIGINT), ("match_id", _BIGINT), ("is_current", _BOOLEAN),
        ("is_primary", _BOOLEAN), ("frames_per_second", _SMALLINT)),
    "off_ball_action": (
        ("off_ball_action_id", _BIGINT), ("match_id", _BIGINT), ("player_id", _BIGINT),
        ("off_ball_action_type_id", _SMALLINT), ("start_frame_id", _BIGINT),
        ("end_frame_id", _BIGINT), ("led_to_hudl_instance_id", _TEXT),
        ("detection_method", _TEXT), ("detection_model_version", _TEXT),
        ("detection_confidence", _CONFIDENCE)),
    "off_ball_action_zone": (
        ("off_ball_action_id", _BIGINT), ("pitch_zone_id", _SMALLINT),
        ("entered_frame_id", _BIGINT)),
    # Last, because the actions say which frames are needed.
    "frame": (
        ("frame_id", _BIGINT), ("capture_id", _BIGINT), ("frame_number", _INT),
        ("period", _SMALLINT), ("period_clock_ms", _INT)),
}


def raw_schema(table: str) -> pa.Schema:
    return pa.schema([(name, kind.arrow) for name, kind in RAW_COLUMNS[table]])


#: In the order they are built and published: what others point at comes first.
STAR_TABLES: tuple[StarTable, ...] = (
    StarTable("dim_date", ("date_key",), (
        ("date_key", _INT), ("full_date", _DATE), ("year", _SMALLINT), ("quarter", _SMALLINT),
        ("month", _SMALLINT), ("month_name", _TEXT), ("day", _SMALLINT),
        ("weekday", _SMALLINT), ("weekday_name", _TEXT), ("is_weekend", _BOOLEAN))),
    StarTable("dim_match", ("match_id",), (
        ("match_id", _BIGINT), ("hudl_game_id", _TEXT), ("tm_axs_event_code", _TEXT),
        ("kickoff_at", _TIMESTAMP), ("home_team_name", _TEXT), ("away_team_name", _TEXT),
        ("pitch_length_m", _SIZE), ("pitch_width_m", _SIZE))),
    StarTable("dim_player", ("player_id",), (
        ("player_id", _BIGINT), ("display_name", _TEXT), ("hudl_player_id", _TEXT),
        ("sfsf_person_id_external", _TEXT))),
    StarTable("dim_action_type", ("off_ball_action_type_id",), (
        ("off_ball_action_type_id", _SMALLINT), ("type_code", _TEXT), ("name", _TEXT),
        ("phase", _TEXT))),
    StarTable("dim_pitch_zone", ("pitch_zone_id",), (
        ("pitch_zone_id", _SMALLINT), ("zone_code", _TEXT), ("name", _TEXT),
        ("x_min", _SIZE), ("x_max", _SIZE), ("y_min", _SIZE), ("y_max", _SIZE),
        ("is_third", _BOOLEAN))),
    StarTable("bridge_action_zone", ("off_ball_action_id", "pitch_zone_id"), (
        ("off_ball_action_id", _BIGINT), ("pitch_zone_id", _SMALLINT), ("is_primary", _BOOLEAN)),
        (("off_ball_action_id", "fact_off_ball_action"), ("pitch_zone_id", "dim_pitch_zone"))),
    StarTable("fact_off_ball_action", ("off_ball_action_id",), (
        ("off_ball_action_id", _BIGINT), ("match_id", _BIGINT), ("player_id", _BIGINT),
        ("off_ball_action_type_id", _SMALLINT), ("primary_zone_id", _SMALLINT),
        ("date_key", _INT),
        ("team_side", _TEXT), ("team_name", _TEXT), ("shirt_number", _SMALLINT),
        ("is_starter", _BOOLEAN), ("is_goalkeeper", _BOOLEAN),
        ("detection_method", _TEXT), ("detection_model_version", _TEXT),
        ("detection_confidence", _CONFIDENCE), ("led_to_hudl_instance_id", _TEXT),
        ("period", _SMALLINT), ("start_clock_ms", _INT), ("duration_s", lake_type("numeric(9,3)"))),
        (("match_id", "dim_match"), ("player_id", "dim_player"),
         ("off_ball_action_type_id", "dim_action_type"), ("primary_zone_id", "dim_pitch_zone"),
         ("date_key", "dim_date"))),
)
