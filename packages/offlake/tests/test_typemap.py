"""Every tracking column has a lake type, and values survive Parquet unchanged."""

import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from offlake.source import to_batch
from offlake.tables import TABLES
from offlake.typemap import UnmappedType, lake_type

ROOT = Path(__file__).resolve().parents[3]


def test_every_copied_column_is_mapped():
    copied = {t.name for t in TABLES}
    with (ROOT / "dictionary" / "oltp_columns.csv").open(encoding="utf-8", newline="") as f:
        rows = [r for r in csv.DictReader(f)
                if r["schema_name"] == "tracking" and r["table_name"] in copied]
    assert {r["table_name"] for r in rows} == copied
    hive = {f"{r['table_name']}.{r['column_name']}":
            lake_type(r["domain_base_type"] or r["data_type"]).hive for r in rows}
    # One column for each kind of type the schema uses.
    assert hive["match.match_id"] == "bigint"
    assert hive["match.hudl_game_id"] == "string"           # uuid
    assert hive["match.tm_axs_event_code"] == "string"      # a domain
    assert hive["match.kickoff_at"] == "timestamp"
    assert hive["match.pitch_length_m"] == "decimal(5,2)"
    assert hive["match_squad.team_side"] == "string"        # char(1)
    assert hive["match_squad.shirt_number"] == "smallint"
    assert hive["match_squad.is_starter"] == "boolean"
    assert hive["frame.frame_number"] == "int"
    assert hive["off_ball_action.detection_confidence"] == "decimal(4,3)"


@pytest.mark.parametrize("postgres_type", [
    "jsonb", "numeric", "numeric(40,2)", "numeric(3,5)", "numeric(5,-2)", "real",
    "double precision", "timestamp without time zone", "date", "text[]", "integer[]",
    "common.dom_fixture_code", "",
])
def test_unlisted_types_are_refused(postgres_type):
    with pytest.raises(UnmappedType):
        lake_type(postgres_type)


TYPES = ("smallint", "integer", "bigint", "boolean", "numeric(7,2)", "character(1)",
         "uuid", "timestamp with time zone")
SCHEMA = pa.schema([(t, lake_type(t).arrow) for t in TYPES])
AT = datetime(2026, 2, 7, 15, 0, 0, 123456, tzinfo=timezone.utc)
ROWS = [
    (-32768, -2**31, -2**63, True, Decimal("-52.50"), "H",
     "0b5f7a52-7a1c-4a39-9c0e-0d6d1f1b2c3d", AT),
    (32767, 2**31 - 1, 2**63 - 1, False, Decimal("99999.99"), "é", "", AT + timedelta(microseconds=1)),
    (None,) * len(TYPES),
]


def test_values_survive_parquet_unchanged(tmp_path):
    pq.write_table(pa.Table.from_batches([to_batch(ROWS, SCHEMA)]), tmp_path / "t.parquet")
    back = pq.read_table(tmp_path / "t.parquet")
    assert back.schema.equals(SCHEMA)
    assert [tuple(row.values()) for row in back.to_pylist()] == ROWS


def test_parquet_types_are_the_agreed_ones(tmp_path):
    pq.write_table(pa.Table.from_batches([to_batch(ROWS, SCHEMA)]), tmp_path / "t.parquet")
    parquet = pq.ParquetFile(tmp_path / "t.parquet").schema
    found = {c.name: (c.physical_type, str(c.logical_type))
             for c in (parquet.column(i) for i in range(len(TYPES)))}
    assert found["smallint"] == ("INT32", "Int(bitWidth=16, isSigned=true)")
    assert found["integer"][0] == "INT32"
    assert found["bigint"][0] == "INT64"
    assert found["boolean"][0] == "BOOLEAN"
    assert found["numeric(7,2)"][1] == "Decimal(precision=7, scale=2)"
    assert found["character(1)"] == found["uuid"] == ("BYTE_ARRAY", "String")
    physical, logical = found["timestamp with time zone"]
    assert physical == "INT64"
    assert "isAdjustedToUTC=true" in logical and "timeUnit=microseconds" in logical


def test_no_rows_still_writes_the_columns(tmp_path):
    pq.write_table(SCHEMA.empty_table(), tmp_path / "t.parquet")
    back = pq.read_table(tmp_path / "t.parquet")
    assert back.num_rows == 0 and back.schema.equals(SCHEMA)


@pytest.mark.parametrize("postgres_type, value", [
    ("smallint", 40000), ("numeric(7,2)", Decimal("1.234")), ("numeric(4,2)", Decimal("100.00")),
])
def test_a_value_that_does_not_fit_is_an_error_not_a_rounding(postgres_type, value):
    with pytest.raises(pa.ArrowInvalid):
        to_batch([(value,)], pa.schema([("c", lake_type(postgres_type).arrow)]))
