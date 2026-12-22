"""Chunked reading, without a database: a stand-in connection counts the fetches."""

import pytest

from offlake.source import Source
from offlake.tables import TABLES

BY_NAME = {t.name: t for t in TABLES}


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.conn.closed += 1

    def execute(self, query, params):
        self.conn.executed.append((query.as_string(None), params))

    def fetchmany(self, size):
        self.conn.fetches.append(size)
        rows, self.conn.rows = self.conn.rows[:size], self.conn.rows[size:]
        return rows


class FakeConnection:
    """Two columns for any table, and ``n`` rows."""

    def __init__(self, n):
        self.rows = [(i, f"u{i}") for i in range(n)]
        self.fetches, self.executed, self.closed = [], [], 0

    def execute(self, query, params=None):
        return self

    def fetchall(self):
        return [("frame_id", "bigint"), ("code", "uuid")]

    def cursor(self, name):
        assert name, "only a named cursor stays on the server"
        return FakeCursor(self)


def test_rows_arrive_in_batches_and_only_when_asked_for():
    conn = FakeConnection(25)
    batches = Source(conn, batch_rows=10).read(BY_NAME["frame"], 7)
    assert conn.fetches == []
    assert next(batches).num_rows == 10
    assert conn.fetches == [10], "the second batch was read before it was needed"
    assert [b.num_rows for b in batches] == [10, 5]
    assert conn.closed == 1


def test_a_partition_without_rows_gives_no_batches():
    assert list(Source(FakeConnection(0), 10).read(BY_NAME["frame"], 7)) == []


def test_the_query_filters_joins_and_orders():
    conn = FakeConnection(1)
    list(Source(conn, 10).read(BY_NAME["player_frame_position"], 7))
    query, params = conn.executed[0]
    assert query == (
        'SELECT t."frame_id", t."code"::text FROM "tracking"."player_frame_position" t'
        " JOIN tracking.frame p ON p.frame_id = t.frame_id WHERE p.capture_id = %s"
        ' ORDER BY "t"."frame_id", "t"."player_id", "t"."captured_at"')
    assert params == [7]


@pytest.mark.parametrize("table, value", [("frame", None), ("match", 7)])
def test_a_partition_value_is_needed_exactly_for_partitioned_tables(table, value):
    with pytest.raises(ValueError, match=table):
        next(Source(FakeConnection(1), 10).read(BY_NAME[table], value))
