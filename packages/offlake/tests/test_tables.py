"""The table list matches the schema that offsim fills."""

import csv
from pathlib import Path

from offsim import schema

from offlake.tables import TABLES

ROOT = Path(__file__).resolve().parents[3]
BY_NAME = {t.name: t for t in TABLES}


def _dictionary() -> list[dict]:
    with (ROOT / "dictionary" / "oltp_columns.csv").open(encoding="utf-8", newline="") as f:
        return [r for r in csv.DictReader(f) if r["schema_name"] == "tracking"]


def test_every_tracking_table_is_copied_except_the_change_log():
    # A table added to the DDL fails here until someone decides about it.
    assert len(TABLES) == len(BY_NAME) == 11
    assert set(BY_NAME) == set(schema.tables()) - {"_change_log"}


def test_keys_are_the_primary_keys():
    keys: dict[str, list[str]] = {}
    for row in _dictionary():
        if row["is_primary_key"] == "yes":
            keys.setdefault(row["table_name"], []).append(row["column_name"])
    assert {name: list(t.key) for name, t in BY_NAME.items()} == {n: keys[n] for n in BY_NAME}


def test_partition_columns_never_clash_with_a_source_column():
    partitioned = {t.name: t.partition.column for t in TABLES if t.partition}
    assert partitioned == {
        "frame": "part_capture_id", "player_frame_position": "part_capture_id",
        "off_ball_action": "part_match_id", "off_ball_action_zone": "part_match_id"}
    for name, column in partitioned.items():
        assert column not in schema.columns(name)
