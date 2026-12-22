"""Read the tracking schema: one snapshot, read-only, a batch at a time."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

import psycopg
import pyarrow as pa
from psycopg import sql

from .config import Config
from .tables import SOURCE_SCHEMA, TABLES, Table
from .typemap import LakeType, UnmappedType, lake_type

#: The SELECT-only role that the schema's 70_audit.sql creates for ingestion.
READ_ROLE = "offball_ingest"

#: Any fixed number does, as long as every load asks for the same one.
_LOCK_KEY = int.from_bytes(b"offlake", "big")


class SourceError(RuntimeError):
    """The source cannot be loaded. The message says what to do about it."""


@dataclass(frozen=True)
class Column:
    name: str
    type: LakeType


class Source:
    """An open snapshot. Get one from :func:`open_source`."""

    def __init__(self, conn: psycopg.Connection, batch_rows: int) -> None:
        self._conn = conn
        self._batch_rows = batch_rows
        self._columns: dict[str, tuple[Column, ...]] = {}

    def snapshot(self) -> tuple[datetime, int]:
        """When the snapshot was taken, and which database it is.

        The oid changes when a database is dropped and created again, which is
        how a later load can tell that all ids have started over.
        """
        return self._conn.execute(
            "SELECT now(), oid::bigint FROM pg_database "
            "WHERE datname = current_database()").fetchone()

    def columns(self, table: Table) -> tuple[Column, ...]:
        """The table's columns in order, from the catalog, with lake types."""
        if table.name not in self._columns:
            rows = self._conn.execute("""
                SELECT a.attname,
                       CASE WHEN t.typtype = 'd' THEN format_type(t.typbasetype, t.typtypmod)
                            ELSE format_type(a.atttypid, a.atttypmod) END
                FROM pg_attribute a
                JOIN pg_type t ON t.oid = a.atttypid
                WHERE a.attrelid = to_regclass(%s) AND a.attnum > 0 AND NOT a.attisdropped
                ORDER BY a.attnum""", [f"{SOURCE_SCHEMA}.{table.name}"]).fetchall()
            columns = []
            for name, postgres_type in rows:
                try:
                    columns.append(Column(name, lake_type(postgres_type)))
                except UnmappedType as exc:
                    raise UnmappedType(f"{SOURCE_SCHEMA}.{table.name}.{name}: {exc}") from None
            self._columns[table.name] = tuple(columns)
        return self._columns[table.name]

    def arrow_schema(self, table: Table) -> pa.Schema:
        return pa.schema([(c.name, c.type.arrow) for c in self.columns(table)])

    def partition_values(self, table: Table) -> list[int]:
        return [row[0] for row in self._conn.execute(table.partition.values)]

    def count(self, table: Table) -> int:
        """All rows of the table, counted without the partition join."""
        return self._conn.execute(sql.SQL("SELECT count(*) FROM {}").format(
            sql.Identifier(SOURCE_SCHEMA, table.name))).fetchone()[0]

    def read(self, table: Table, partition_value: int | None = None) -> Iterator[pa.RecordBatch]:
        """The rows of a table, or of one of its partitions, in key order.

        The server-side cursor keeps the result in PostgreSQL. Python holds one
        batch at a time, however large the table is.
        """
        if (partition_value is None) != (table.partition is None):
            raise ValueError(f"{table.name}: a partition value is needed exactly when "
                             "the table is partitioned")
        schema = self.arrow_schema(table)
        with self._conn.cursor(name="offlake_read") as cursor:
            cursor.execute(self._select(table), [] if table.partition is None else [partition_value])
            while rows := cursor.fetchmany(self._batch_rows):
                yield to_batch(rows, schema)

    def _select(self, table: Table) -> sql.Composed:
        columns = sql.SQL(", ").join(
            sql.SQL("t.{}::text" if c.type.as_text else "t.{}").format(sql.Identifier(c.name))
            for c in self.columns(table))
        query = sql.SQL("SELECT {} FROM {} t").format(
            columns, sql.Identifier(SOURCE_SCHEMA, table.name))
        if table.partition is not None:
            query += sql.SQL(f" {table.partition.join} WHERE {table.partition.expression} = %s")
        return query + sql.SQL(" ORDER BY {}").format(
            sql.SQL(", ").join(sql.Identifier("t", k) for k in table.key))


def to_batch(rows: Sequence[tuple], schema: pa.Schema) -> pa.RecordBatch:
    """Rows as Arrow columns. A value that does not fit its type is an error."""
    return pa.RecordBatch.from_arrays(
        [pa.array(values, type=field.type) for values, field in zip(zip(*rows), schema)],
        schema=schema)


@contextmanager
def open_source(config: Config) -> Iterator[Source]:
    """Open one read-only snapshot, so that all tables show the same moment.

    It also holds a lock until it closes, so two loads cannot run together, and
    no load can delete files while they are being verified. Everything a load or
    verify does must therefore happen inside this block.
    """
    try:
        conn = psycopg.connect(
            host=config.postgres_host, port=config.postgres_port, user=config.postgres_user,
            password=config.postgres_password, dbname=config.source_database,
            connect_timeout=5, options="-c timezone=UTC")
    except psycopg.OperationalError as exc:
        raise SourceError(f"cannot open database {config.source_database} on "
                          f"{config.postgres_host}:{config.postgres_port}: {exc}") from exc
    with conn:
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        conn.read_only = True
        missing = [t.name for t in TABLES if conn.execute(
            "SELECT to_regclass(%s) IS NULL", [f"{SOURCE_SCHEMA}.{t.name}"]).fetchone()[0]]
        if missing:
            raise SourceError(f"{config.source_database} has no {SOURCE_SCHEMA} tables "
                              f"({', '.join(missing)}): run `make seed` first")
        conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(READ_ROLE)))
        if not conn.execute("SELECT pg_try_advisory_xact_lock(%s)", [_LOCK_KEY]).fetchone()[0]:
            raise SourceError("another load or verify is already running")
        # An empty source would replace a full lake with nothing.
        if not conn.execute("SELECT EXISTS (SELECT 1 FROM tracking.match)").fetchone()[0]:
            raise SourceError(f"{config.source_database} holds no matches: run `make seed` first")
        yield Source(conn, config.batch_rows)
