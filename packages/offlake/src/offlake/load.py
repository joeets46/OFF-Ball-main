"""The full load: replace every lake table with what the source holds now.

The order is the point. Write and check all files, then point the tables at
them, and only then delete the old files. Whatever fails, the tables always
point at complete files, and the next load removes what was left behind.
"""

from __future__ import annotations

import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pyarrow.parquet as pq

from .config import Config
from .hdfs import Hdfs
from .metastore import Files, Metastore, TableVersion, open_metastore
from .source import Source, open_source
from .tables import TABLES, Table

FILE_NAME = "part-00000.parquet"

#: One folder per load, named after its time. Cleaning up deletes only
#: folders with exactly this kind of name.
_RUN_ID = re.compile(r"run_\d{8}T\d{12}Z")
_RUN_NAME = "run_%Y%m%dT%H%M%S%fZ"


class LoadError(RuntimeError):
    """The files do not match the source, so nothing was published."""


@dataclass(frozen=True)
class Loaded:
    run_id: str
    #: Rows by table.
    rows: dict[str, int]


def run_load(config: Config, log: Callable[[str], None] = print) -> Loaded:
    """The ``offlake load`` command."""
    hdfs = Hdfs(config)
    hdfs.check()
    # The source stays open to the end, because it holds the lock.
    with open_metastore(config) as metastore, open_source(config) as source:
        return full_load(source, hdfs, metastore, config, log)


def full_load(source: Source, hdfs: Hdfs, metastore: Metastore, config: Config,
              log: Callable[[str], None] = print) -> Loaded:
    metastore.ensure_database(config.lake_fs + config.lake_root)
    snapshot_at, database_oid = source.snapshot()
    run_id = run_name(snapshot_at)
    # All types first: an unknown one must stop the load before it writes.
    for table in TABLES:
        source.columns(table)

    log(f"{config.source_database} at {snapshot_at:%Y-%m-%d %H:%M:%S} UTC, {run_id}")
    versions = []
    for table in TABLES:
        files = _write_table(source, hdfs, table, config, run_id)
        rows = sum(f.row_count for f in files.values())
        expected = source.count(table)
        if rows != expected:
            raise LoadError(f"{table.name}: {rows:,} rows written, but the source has "
                            f"{expected:,}; nothing was published")
        log(f"  wrote     {table.name:<22} {rows:>12,} rows  {len(files):>3} file(s)")
        versions.append(_version(source, table, files, config, {
            "offlake.run_id": run_id,
            "offlake.snapshot_at": snapshot_at.isoformat(),
            "offlake.source_db_oid": str(database_oid),
            "offlake.row_count": str(rows)}))

    for version in versions:
        metastore.publish(version)
    log(f"  published {len(versions)} tables in Hive database {config.hive_database}")

    removed = sum(remove_old(hdfs, metastore, table, config) for table in TABLES)
    log(f"  removed   {removed} old folder(s)")
    return Loaded(run_id, {v.name: int(v.properties["offlake.row_count"]) for v in versions})


def run_name(moment: datetime) -> str:
    """The folder name for a load at this UTC time."""
    return moment.strftime(_RUN_NAME)


def _write_table(source: Source, hdfs: Hdfs, table: Table, config: Config,
                 run_id: str) -> dict[int | None, Files]:
    """Write a table's files. The key is the partition value, or None without partitions."""
    files = {}
    for value in [None] if table.partition is None else source.partition_values(table):
        folder = _folder(config, table, value) + "/" + run_id
        with tempfile.TemporaryDirectory(prefix="offlake_") as tmp:
            local = Path(tmp) / FILE_NAME
            rows = _write_parquet(source, table, value, local)
            # An empty partition is left out. An empty table still needs a file.
            if rows == 0 and value is not None:
                continue
            hdfs.upload(local, f"{folder}/{FILE_NAME}")
        files[value] = Files(config.lake_fs + folder, rows)
    return files


def _write_parquet(source: Source, table: Table, value: int | None, local: Path) -> int:
    """Stream rows into one Parquet file, a row group per batch. Returns the row count."""
    rows = 0
    with pq.ParquetWriter(local, source.arrow_schema(table), compression="snappy") as writer:
        for batch in source.read(table, value):
            writer.write_batch(batch)
            rows += batch.num_rows
    stored = pq.read_metadata(local).num_rows
    if stored != rows:
        raise LoadError(f"{table.name}: read {rows:,} rows, but the file holds {stored:,}")
    return rows


def _version(source: Source, table: Table, files: dict[int | None, Files], config: Config,
             properties: dict[str, str]) -> TableVersion:
    columns = tuple((c.name, c.type.hive) for c in source.columns(table))
    if table.partition is None:
        return TableVersion(table.name, columns, files[None].location, properties)
    return TableVersion(table.name, columns, config.lake_fs + _folder(config, table), properties,
                        table.partition.column, files)


def _folder(config: Config, table: Table, value: int | None = None) -> str:
    folder = f"{config.lake_root}/{table.name}"
    return folder if value is None else f"{folder}/{table.partition.column}={value}"


def remove_old(hdfs: Hdfs, metastore: Metastore, table: Table, config: Config) -> int:
    """Delete the load folders that the Hive table does not use. Returns how many."""
    used = metastore.locations(table.name)
    base = _folder(config, table)
    if table.partition is None:
        parents = [base]
    else:
        prefix = table.partition.column + "="
        parents = [f"{base}/{name}" for name in hdfs.folders(base) if name.startswith(prefix)]
    removed = 0
    for parent in parents:
        for name in hdfs.folders(parent):
            path = f"{parent}/{name}"
            if _RUN_ID.fullmatch(name) and config.lake_fs + path not in used:
                hdfs.delete(path)
                removed += 1
        # The folder of a partition that no longer exists.
        if parent != base and hdfs.is_empty(parent):
            hdfs.delete(parent)
    return removed
