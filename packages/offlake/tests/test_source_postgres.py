"""The reading side against a real PostgreSQL 18, in its own database.

Skipped, not failed, when the database is not running. Never uses offball_sim.
"""

import dataclasses

import pyarrow as pa
import pytest

from offlake.source import SourceError, open_source
from offlake.tables import TABLES

psycopg = pytest.importorskip("psycopg")
pytestmark = pytest.mark.database

BY_NAME = {t.name: t for t in TABLES}


def _read(source, table) -> pa.Table:
    values = source.partition_values(table) if table.partition else [None]
    return pa.Table.from_batches([b for v in values for b in source.read(table, v)],
                                 source.arrow_schema(table))


def _plain(value):
    """A value as psycopg gives it, in the form the lake keeps it."""
    return str(value) if value.__class__.__name__ == "UUID" else value


@pytest.mark.parametrize("name", BY_NAME)
def test_every_row_and_value_is_read_unchanged(db, name):
    config, conn = db
    table = BY_NAME[name]
    order = ", ".join(table.key)
    expected = [tuple(_plain(v) for v in row) for row in
                conn.execute(f"SELECT * FROM tracking.{name} ORDER BY {order}")]
    with open_source(config) as source:
        read = _read(source, table)
        assert source.count(table) == len(expected) > 0
    keys = [read.column_names.index(k) for k in table.key]
    rows = sorted((tuple(r.values()) for r in read.to_pylist()),
                  key=lambda r: [r[i] for i in keys])
    assert rows == expected


def test_large_tables_come_in_batches(db):
    with open_source(db[0]) as source:
        table = BY_NAME["player_frame_position"]
        sizes = [b.num_rows for b in source.read(table, source.partition_values(table)[0])]
    assert len(sizes) > 1 and set(sizes[:-1]) == {1000} and sizes[-1] <= 1000


def test_rows_written_during_a_load_are_not_seen(db):
    config, conn = db
    with open_source(config) as source:
        before = source.count(BY_NAME["player"])
        conn.execute("INSERT INTO tracking.player (player_id, display_name) VALUES (1, 'Late')")
        try:
            assert source.count(BY_NAME["player"]) == before
        finally:
            conn.execute("DELETE FROM tracking.player WHERE player_id = 1")


def test_the_source_cannot_be_written(db):
    """Two protections: the transaction is read-only, and the role may only SELECT."""
    with open_source(db[0]) as source:
        assert source._conn.execute(
            "SELECT current_user, has_table_privilege('tracking.match', 'DELETE')"
        ).fetchone() == ("offball_ingest", False)
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            source._conn.execute("DELETE FROM tracking.match")


def test_two_loads_cannot_run_together(db):
    with open_source(db[0]):
        with pytest.raises(SourceError, match="already running"), open_source(db[0]):
            pass
    with open_source(db[0]):
        pass  # released again


def test_a_database_without_the_tables_says_what_to_do(db):
    with pytest.raises(SourceError, match="make seed"), \
            open_source(dataclasses.replace(db[0], source_database="postgres")):
        pass
