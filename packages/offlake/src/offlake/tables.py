"""The eleven tables that are copied, and how each is split into partitions.

A partition is the unit that a load replaces, so it follows how the source
changes: a capture is delivered whole, and actions change one match at a time.
Small tables have no partition and are always replaced whole.

The partition column is extra. It is named ``part_*`` so that it never clashes
with a source column, and it lives in the folder name, not in the files.
"""

from __future__ import annotations

from dataclasses import dataclass

SOURCE_SCHEMA = "tracking"


@dataclass(frozen=True)
class Partition:
    column: str
    #: The value for a row of the table, which is aliased ``t``.
    expression: str
    #: Every value there can be. One without rows gets no partition.
    values: str
    #: The parent to join when the table does not hold the value itself.
    join: str = ""


@dataclass(frozen=True)
class Table:
    name: str
    #: The primary key. Rows are read in this order, so a load is repeatable.
    key: tuple[str, ...]
    partition: Partition | None = None


_CAPTURES = "SELECT capture_id FROM tracking.capture ORDER BY capture_id"
_MATCHES = "SELECT match_id FROM tracking.match ORDER BY match_id"

TABLES: tuple[Table, ...] = (
    # Lookups, seeded by the DDL.
    Table("off_ball_action_type", ("off_ball_action_type_id",)),
    Table("pitch_zone", ("pitch_zone_id",)),
    # Small tables.
    Table("match", ("match_id",)),
    Table("player", ("player_id",)),
    Table("match_squad", ("match_id", "player_id")),
    Table("capture", ("capture_id",)),
    Table("capture_period", ("capture_id", "period")),
    # One partition per capture.
    Table("frame", ("frame_id",),
          Partition("part_capture_id", "t.capture_id", _CAPTURES)),
    Table("player_frame_position", ("frame_id", "player_id", "captured_at"),
          Partition("part_capture_id", "p.capture_id", _CAPTURES,
                    join="JOIN tracking.frame p ON p.frame_id = t.frame_id")),
    # One partition per match.
    Table("off_ball_action", ("off_ball_action_id",),
          Partition("part_match_id", "t.match_id", _MATCHES)),
    Table("off_ball_action_zone", ("off_ball_action_id", "pitch_zone_id"),
          Partition("part_match_id", "p.match_id", _MATCHES,
                    join="JOIN tracking.off_ball_action p"
                         " ON p.off_ball_action_id = t.off_ball_action_id")),
)
