"""Read the lake back through Hive and compare it with the source, row by row.

It starts from the metastore, as any reader would, so it checks the table
definitions and the files together. Both sides are read in key order, one batch
at a time.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pyarrow as pa
import pyarrow.parquet as pq

from .config import Config
from .hdfs import Hdfs
from .metastore import Metastore, Published, open_metastore
from .source import Source, open_source
from .tables import TABLES, Table


class WrongFile(ValueError):
    """A Parquet file whose columns are not the table's."""


def run_verify(config: Config, log: Callable[[str], None] = print) -> list[str]:
    """The ``offlake verify`` command. Returns the differences; none is good."""
    hdfs = Hdfs(config)
    hdfs.check()
    with open_metastore(config) as metastore, open_source(config) as source:
        return verify(source, hdfs, metastore, config, log)


def verify(source: Source, hdfs: Hdfs, metastore: Metastore, config: Config,
           log: Callable[[str], None] = print) -> list[str]:
    log(f"comparing Hive database {config.hive_database} with {config.source_database}")
    problems, loads = [], set()
    for table in TABLES:
        published = metastore.published(table.name)
        if published is None:
            rows, found = 0, ["there is no such Hive table"]
        else:
            loads.add(published.properties.get("offlake.snapshot_at", "unknown"))
            rows, found = _compare_table(source, hdfs, published, table, config)
        log(f"  {'DIFFERENT' if found else 'same':<9} {table.name:<22} {rows:>12,} rows compared")
        for problem in found:
            log(f"            {problem}")
            problems.append(f"{table.name}: {problem}")
    if problems:
        log(f"{len(problems)} difference(s). Last load: {', '.join(sorted(loads)) or 'never'}. "
            "If the source has changed since then, load again.")
    else:
        log("the lake equals the source")
    return problems


def _compare_table(source: Source, hdfs: Hdfs, published: Published, table: Table,
                   config: Config) -> tuple[int, list[str]]:
    """The rows compared, and at most one difference for each partition."""
    problems, total = [], 0
    expected = tuple((c.name, c.type.hive) for c in source.columns(table))
    if published.columns != expected:
        wrong = sorted(set(published.columns) ^ set(expected)) or "another order"
        problems.append(f"the Hive columns are not the source's: {wrong}")
    schema = source.arrow_schema(table)
    in_source = [None] if table.partition is None else source.partition_values(table)
    in_lake = published.folders
    if (None in in_source) != (None in in_lake) and in_lake:
        return 0, [*problems, "the Hive table is not partitioned as expected"]
    for value in sorted({*in_source, *in_lake}, key=lambda v: (v is not None, v)):
        # A partition that one side does not have is compared with no rows.
        ours = source.read(table, value) if value in in_source else iter(())
        theirs = lake_rows(hdfs, in_lake[value], schema, config) if value in in_lake else iter(())
        try:
            rows, problem = compare_rows(ours, theirs, table.key)
        except WrongFile as exc:
            rows, problem = 0, str(exc)
        total += rows
        if problem:
            where = "" if value is None else f"{table.partition.column}={value}: "
            problems.append(where + problem)
    return total, problems


def lake_rows(hdfs: Hdfs, location: str, schema: pa.Schema, config: Config,
              other_columns: bool = False) -> Iterator[pa.RecordBatch]:
    """Every row in a folder. Like Hive, it reads all files except hidden ones.

    The files must have exactly the columns of ``schema``. With ``other_columns``
    they may have more, which are not read.
    """
    folder = location.removeprefix(config.lake_fs)
    for name in sorted(hdfs.files(folder)):
        if name.startswith(("_", ".")):
            continue
        with hdfs.open(f"{folder}/{name}") as stream:
            file = pq.ParquetFile(stream)
            stored = file.schema_arrow
            if other_columns:
                stored = pa.schema([f for f in stored if f.name in schema.names])
            if not stored.equals(schema):
                raise WrongFile(f"{folder}/{name} has other columns or types than expected")
            yield from file.iter_batches(batch_size=config.batch_rows, columns=schema.names)


def compare_rows(source: Iterator[pa.RecordBatch], lake: Iterator[pa.RecordBatch],
                 key: tuple[str, ...], names: tuple[str, str] = ("Postgres", "the lake"),
                 ) -> tuple[int, str | None]:
    """The number of equal rows, and the first difference if there is one.

    The two sides may cut their batches at different rows. ``names`` is what a
    message calls them.
    """
    ours = theirs = None
    same = 0
    while True:
        ours, theirs = _more(ours, source), _more(theirs, lake)
        if ours is None and theirs is None:
            return same, None
        if ours is None or theirs is None:
            row = (theirs if ours is None else ours).slice(0, 1).to_pylist()[0]
            return same, f"{_name(row, key)} is only in {names[1] if ours is None else names[0]}"
        size = min(ours.num_rows, theirs.num_rows)
        left, right = ours.slice(0, size), theirs.slice(0, size)
        if not left.equals(right):
            for i, (a, b) in enumerate(zip(left.to_pylist(), right.to_pylist())):
                if a != b:
                    column = next(c for c in a if a[c] != b[c])
                    return same + i, (f"{_name(a, key)}: {column} is {a[column]} in {names[0]}, "
                                      f"{b[column]} in {names[1]}")
        same += size
        ours, theirs = ours.slice(size), theirs.slice(size)


def _more(batch: pa.RecordBatch | None, batches: Iterator[pa.RecordBatch]) -> pa.RecordBatch | None:
    """``batch`` while it has rows, then the next one that has, then None."""
    while batch is None or batch.num_rows == 0:
        batch = next(batches, None)
        if batch is None:
            return None
    return batch


def _name(row: dict, key: tuple[str, ...]) -> str:
    return "row " + ", ".join(f"{k}={row[k]}" for k in key)
