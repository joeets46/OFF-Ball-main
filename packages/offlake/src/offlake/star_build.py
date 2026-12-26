"""Build the star schema from the raw lake tables."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import duckdb
import pyarrow as pa

from .star_tables import STAR_TABLES

_SQL = Path(__file__).parent / "star_sql"

_DUCKDB = {
    "memory_limit": "256MB",
    "threads": 1,
    # The queries see only the tables they are given: no downloads, no files,
    # and no Python variable that happens to have a table's name.
    "autoinstall_known_extensions": False,
    "autoload_known_extensions": False,
    "enable_external_access": False,
    "python_enable_replacements": False,
}


class BuildError(RuntimeError):
    """The star tables cannot be built correctly, so nothing was published."""


def transform(raw: Mapping[str, pa.Table]) -> dict[str, pa.Table]:
    """The star tables, by name, for the raw tables, by name.

    Every query can use the raw tables and the results of the queries before it.
    """
    with duckdb.connect(":memory:", config=_DUCKDB) as db:
        for name, table in raw.items():
            db.register(name, _utc_without_zone(table))
        star = {}
        for table in STAR_TABLES:
            if table.name == "bridge_action_zone":
                # Not a star table: the rule that the bridge and the fact share.
                db.register("primary_zone", _run(db, "primary_zone"))
            result = _run(db, table.name)
            schema = table.arrow_schema
            if result.column_names != schema.names:
                raise BuildError(f"{table.name}.sql returns the columns {result.column_names}, "
                                 f"not {schema.names}")
            star[table.name] = result.cast(schema)
            db.register(table.name, result)
        return star


def _run(db: duckdb.DuckDBPyConnection, name: str) -> pa.Table:
    return db.sql((_SQL / f"{name}.sql").read_text(encoding="utf-8")).to_arrow_table()


def _utc_without_zone(table: pa.Table) -> pa.Table:
    """The same UTC times without the zone, for which DuckDB needs an extension."""
    return table.cast(pa.schema([
        pa.field(f.name, pa.timestamp("us")) if pa.types.is_timestamp(f.type) else f
        for f in table.schema]))
