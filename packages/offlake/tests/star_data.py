"""A small raw lake, written by hand, with every case that the star schema must handle.

Match 1 was delivered twice: capture 10 is old, 11 is current. The frames of
capture 11 are 1100 to 1199, numbered 0 to 99, at 25 a second. Match 2 has
capture 20 with frames 2000 to 2009, at 10 a second.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pyarrow as pa

from offlake.typemap import lake_type

DEFENSIVE, MIDDLE, FINAL, BOX, RIGHT, LEFT = 1, 2, 3, 4, 5, 6
RUN, PRESS = 1, 4

_COLUMNS = {
    "match": "match_id bigint, hudl_game_id uuid, tm_axs_event_code text,"
             " kickoff_at timestamp with time zone, home_team_name text, away_team_name text,"
             " pitch_length_m numeric(5,2), pitch_width_m numeric(5,2),"
             " created_at timestamp with time zone",
    "player": "player_id bigint, display_name text, hudl_player_id uuid,"
              " sfsf_person_id_external text",
    "match_squad": "match_id bigint, player_id bigint, team_side text, shirt_number smallint,"
                   " is_starter boolean, is_goalkeeper boolean",
    "off_ball_action_type": "off_ball_action_type_id smallint, type_code text, name text,"
                            " phase text",
    "pitch_zone": "pitch_zone_id smallint, zone_code text, name text, x_min numeric(5,2),"
                  " x_max numeric(5,2), y_min numeric(5,2), y_max numeric(5,2)",
    "capture": "capture_id bigint, match_id bigint, is_current boolean, is_primary boolean,"
               " frames_per_second smallint",
    "frame": "frame_id bigint, capture_id bigint, frame_number integer, period smallint,"
             " period_clock_ms integer",
    "off_ball_action": "off_ball_action_id bigint, match_id bigint, player_id bigint,"
                       " off_ball_action_type_id smallint, start_frame_id bigint,"
                       " end_frame_id bigint, led_to_hudl_instance_id uuid,"
                       " detection_method text, detection_model_version text,"
                       " detection_confidence numeric(4,3)",
    "off_ball_action_zone": "off_ball_action_id bigint, pitch_zone_id smallint,"
                            " entered_frame_id bigint",
}


def _utc(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=timezone.utc)


def _model(action, match, player, kind, start, end, confidence="0.900", shot=None):
    return (action, match, player, kind, start, end, shot, "model", "v1", Decimal(confidence))


def _analyst(action, match, player, kind):
    return (action, match, player, kind, None, None, None, "analyst", None, None)


def rows() -> dict[str, list[tuple]]:
    """New lists each time, so a test may change them."""
    size = (Decimal("105.00"), Decimal("68.00"))
    return {
        "match": [
            (1, "game-1", "EV1", _utc(2026, 2, 7, 15), "Reds", "Blues", *size, _utc(2026, 1, 1)),
            # Already 1 January in most of the world, but not in UTC.
            (2, None, None, _utc(2026, 12, 31, 23, 30), "Blues", "Reds", *size, _utc(2026, 1, 1)),
        ],
        "player": [(7, "Ana", "hudl-7", "P7"), (8, "Bo", None, None), (9, "Cy", None, None)],
        # Player 7 wears another shirt, and plays away, in match 2.
        "match_squad": [(1, 7, "H", 10, True, False), (1, 8, "A", 1, True, True),
                        (2, 7, "A", 20, False, False)],
        "off_ball_action_type": [(RUN, "RUN_IN_BEHIND", "Run in behind", "in_possession"),
                                 (PRESS, "PRESS", "Press", "out_of_possession")],
        "pitch_zone": [(i, code, code.title(), *map(Decimal, edges)) for i, code, edges in (
            (DEFENSIVE, "DEFENSIVE_THIRD", ("0.00", "33.33", "0.00", "100.00")),
            (MIDDLE, "MIDDLE_THIRD", ("33.33", "66.67", "0.00", "100.00")),
            (FINAL, "FINAL_THIRD", ("66.67", "100.00", "0.00", "100.00")),
            (BOX, "PENALTY_BOX", ("84.29", "100.00", "20.35", "79.65")),
            (RIGHT, "RIGHT_HALF_SPACE", ("0.00", "100.00", "20.35", "36.53")),
            (LEFT, "LEFT_HALF_SPACE", ("0.00", "100.00", "63.47", "79.65")))],
        "capture": [(10, 1, False, True, 25), (11, 1, True, True, 25), (20, 2, True, True, 10)],
        "frame": [(100 * c + n, c, n, 1 if n < 50 else 2, (n % 50) * 40)
                  for c in (10, 11) for n in range(100)]
                 + [(2000 + n, 20, n, 1, n * 100) for n in range(10)],
        "off_ball_action": [
            _model(1, 1, 7, RUN, 1110, 1160, "0.875", shot="shot-1"),
            _model(2, 1, 8, PRESS, 1150, 1151),
            _analyst(3, 1, 7, RUN),
            _analyst(4, 1, 7, RUN),
            _model(5, 1, 7, RUN, 1120, 1130),
            _model(6, 1, 7, RUN, 1120, 1130),
            _model(7, 2, 7, RUN, 2000, 2003),
            _model(8, 1, 9, RUN, 1120, 1130),
            _analyst(9, 1, 7, RUN),
        ],
        "off_ball_action_zone": [
            # 1: from the middle into the final third. The box came last.
            (1, FINAL, 1130), (1, MIDDLE, 1110), (1, LEFT, 1110), (1, BOX, 1140),
            # 2: one third.
            (2, DEFENSIVE, 1150),
            # 3: an analyst's, with one third. 4: with two, so the order is unknown.
            (3, FINAL, None), (3, BOX, None), (4, MIDDLE, None), (4, FINAL, None),
            # 5: no zone at all. 6: only a zone that is not a third.
            (6, RIGHT, 1120),
            # 7: on the line between two thirds in the same frame.
            (7, FINAL, 2000), (7, MIDDLE, 2000),
            (8, MIDDLE, 1120),
            # 9: only one of two thirds has a time.
            (9, MIDDLE, None), (9, DEFENSIVE, 1120),
        ],
    }


def raw_tables(data: dict[str, list[tuple]] | None = None) -> dict[str, pa.Table]:
    """The rows as Arrow tables, with the types that a load writes."""
    data = data or rows()
    tables = {}
    for name, spec in _COLUMNS.items():
        fields = [column.split(" ", 1) for column in spec.split(", ")]
        schema = pa.schema([(column, lake_type(kind).arrow) for column, kind in fields])
        tables[name] = pa.Table.from_pylist(
            [dict(zip(schema.names, row, strict=True)) for row in data[name]], schema=schema)
    return tables
