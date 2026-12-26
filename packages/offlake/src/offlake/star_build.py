"""Build the star schema from the raw lake tables.

Only the lake is read, never PostgreSQL. As in a load, the order is the point:
build and check everything, write all files, switch the Hive tables, and only
then delete the old files.

A load holds a lock in PostgreSQL, and a build cannot. Instead it checks, just
before the switch, that nobody replaced the raw tables or deleted the new files.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .config import Config
from .hdfs import Hdfs
from .load import FILE_NAME, remove_old, run_name
from .metastore import Metastore, Published, TableVersion, open_metastore
from .star_tables import RAW_COLUMNS, STAR_TABLES, UNKNOWN_ZONE, StarTable, raw_schema
from .tables import Table
from .verify import WrongFile, lake_rows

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


@dataclass(frozen=True)
class Built:
    run_id: str
    #: The raw load it was built from.
    raw_run_id: str
    #: Rows by table.
    rows: dict[str, int]


def run_star_build(config: Config, log: Callable[[str], None] = print) -> Built:
    """The ``offlake star-build`` command."""
    # For the star folder: this object refuses to write or delete anywhere else.
    hdfs = Hdfs(config.for_star())
    hdfs.check()
    with open_metastore(config) as raw, open_metastore(config.for_star()) as star:
        return build(hdfs, raw, star, config, log)


def build(hdfs: Hdfs, raw: Metastore, star: Metastore, config: Config,
          log: Callable[[str], None] = print, now: datetime | None = None) -> Built:
    target = config.for_star()
    now = now or datetime.now(timezone.utc)
    run_id = run_name(now)
    published = _published(raw, config)
    raw_run_id = _raw_run_id(published)
    log(f"{config.hive_database} from load {raw_run_id}, {run_id}")

    source = _read(hdfs, published, config)
    tables = transform(source)
    if problems := check(source, tables):
        raise BuildError("nothing was published: " + "; ".join(problems))

    star.ensure_database(target.lake_fs + target.lake_root,
                         "Star schema of the off-ball actions, built by offlake")
    versions = []
    for table in STAR_TABLES:
        rows = tables[table.name].num_rows
        location = _write(hdfs, table, tables[table.name], target, run_id)
        log(f"  wrote     {table.name:<22} {rows:>12,} rows")
        versions.append(TableVersion(
            table.name, tuple((name, kind.hive) for name, kind in table.columns), location, {
                "offlake.run_id": run_id,
                "offlake.built_at": now.isoformat(),
                "offlake.raw_run_id": raw_run_id,
                "offlake.row_count": str(rows)}))

    if _raw_run_id(_published(raw, config)) != raw_run_id:
        raise BuildError("the raw tables were loaded again during the build, so nothing was "
                         "published: build again")
    for version in versions:
        if FILE_NAME not in hdfs.files(version.location.removeprefix(target.lake_fs)):
            raise BuildError(f"the new files of {version.name} are gone, so nothing was "
                             "published: is another build running?")
    for version in versions:
        star.publish(version)
    log(f"  published {len(versions)} tables in Hive database {target.hive_database}")
    removed = sum(remove_old(hdfs, star, Table(t.name, t.key), target) for t in STAR_TABLES)
    log(f"  removed   {removed} old folder(s)")

    fact = tables["fact_off_ball_action"]
    unknown = pc.sum(pc.equal(fact["primary_zone_id"], UNKNOWN_ZONE)).as_py() or 0
    log(f"  note      {unknown} action(s) with an unknown starting third, "
        f"{fact['team_side'].null_count} by a player missing from the squad")
    return Built(run_id, raw_run_id, {name: t.num_rows for name, t in tables.items()})


# -- read -------------------------------------------------------------------

def _published(raw: Metastore, config: Config) -> dict[str, Published]:
    found = {name: raw.published(name) for name in RAW_COLUMNS}
    if missing := [name for name, table in found.items() if table is None]:
        raise BuildError(f"Hive database {config.hive_database} has no table "
                         f"{', '.join(missing)}: run `make lake-load` first")
    return found


def _raw_run_id(published: Mapping[str, Published]) -> str:
    """The load that all raw tables come from."""
    runs = {table.properties.get("offlake.run_id", "unknown") for table in published.values()}
    if len(runs) != 1:
        raise BuildError(f"the raw tables come from different loads ({', '.join(sorted(runs))}): "
                         "wait for `make lake-load` to end, or run it again")
    return runs.pop()


def _read(hdfs: Hdfs, published: Mapping[str, Published], config: Config) -> dict[str, pa.Table]:
    """The raw columns that the queries need, and of the frames only the rows."""
    raw: dict[str, pa.Table] = {}

    def rows(name: str, folders: list[str]):
        for folder in folders:
            yield from lake_rows(hdfs, folder, raw_schema(name), config, other_columns=True)

    try:
        for name in RAW_COLUMNS:
            if name == "frame":
                continue
            folders = published[name].folders
            raw[name] = pa.Table.from_batches(
                rows(name, [folders[v] for v in sorted(folders, key=lambda v: v or 0)]),
                raw_schema(name))
            expected = int(published[name].properties["offlake.row_count"])
            if raw[name].num_rows != expected:
                raise BuildError(f"{name}: read {raw[name].num_rows:,} rows, but {expected:,} "
                                 "were loaded; nothing was published")
        # Of millions of frames, only those where an action starts, ends or
        # enters a zone. Superseded and secondary captures are not opened.
        needed = pa.chunked_array(
            [chunk for name, column in _FRAME_COLUMNS for chunk in raw[name][column].chunks],
            pa.int64()).drop_null().unique()
        folders = [folder for capture, folder in sorted(published["frame"].folders.items())
                   if capture in _current_captures(raw["capture"])]
        raw["frame"] = pa.Table.from_batches(
            (batch.filter(pc.is_in(batch["frame_id"], value_set=needed))
             for batch in rows("frame", folders)), raw_schema("frame"))
    except WrongFile as exc:
        raise BuildError(f"{exc}; nothing was published") from exc
    except FileNotFoundError as exc:
        raise BuildError(f"a raw file is gone ({exc}), so nothing was published: "
                         "is `make lake-load` running?") from exc
    return raw


_FRAME_COLUMNS = (("off_ball_action", "start_frame_id"), ("off_ball_action", "end_frame_id"),
                  ("off_ball_action_zone", "entered_frame_id"))


def _current_captures(captures: pa.Table) -> dict[int, int]:
    """Capture to match, for the current primary captures."""
    return {c["capture_id"]: c["match_id"] for c in captures.to_pylist()
            if c["is_current"] and c["is_primary"]}


# -- transform --------------------------------------------------------------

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


# -- check ------------------------------------------------------------------

def check(raw: Mapping[str, pa.Table], star: Mapping[str, pa.Table]) -> list[str]:
    """What is wrong with the star tables; nothing is good."""
    problems = _wrong_frames(raw)
    keys = {t.name: _keys(star[t.name], t.key) for t in STAR_TABLES}
    for table in STAR_TABLES:
        if len(set(keys[table.name])) != star[table.name].num_rows:
            problems.append(f"{table.name} has duplicate keys")
        for column, dimension in table.references:
            known = {key[0] for key in keys[dimension]}
            lost = set(star[table.name][column].to_pylist()) - known
            if lost:
                problems.append(f"{table.name}.{column} has {len(lost)} value(s) that are not in "
                                f"{dimension}, such as {next(iter(lost))}")
    for name, source in (("fact_off_ball_action", "off_ball_action"),
                         ("bridge_action_zone", "off_ball_action_zone")):
        key = next(t.key for t in STAR_TABLES if t.name == name)
        if sorted(keys[name]) != sorted(_keys(raw[source], key)):
            problems.append(f"{name} does not have exactly the rows of {source}")
    return problems


def _keys(table: pa.Table, columns: tuple[str, ...]) -> list[tuple]:
    return list(zip(*(table[c].to_pylist() for c in columns)))


def _wrong_frames(raw: Mapping[str, pa.Table]) -> list[str]:
    """Actions whose frames are not in the current primary capture of their match."""
    captures = _current_captures(raw["capture"])
    match_of_frame = {f: captures.get(c) for f, c in _keys(raw["frame"], ("frame_id", "capture_id"))}
    match_of_action = dict(_keys(raw["off_ball_action"], ("off_ball_action_id", "match_id")))
    wrong = {action for name, column in _FRAME_COLUMNS
             for action, frame in _keys(raw[name], ("off_ball_action_id", column))
             if frame is not None and (match_of_frame.get(frame) is None
                                       or match_of_frame[frame] != match_of_action.get(action))}
    if not wrong:
        return []
    return [f"{len(wrong)} action(s) use frames outside the current primary capture of their "
            f"match, such as action {min(wrong)}"]


# -- write ------------------------------------------------------------------

def _write(hdfs: Hdfs, table: StarTable, rows: pa.Table, target: Config, run_id: str) -> str:
    """Write a table's only file. Returns the folder, as Hive stores it."""
    folder = f"{target.lake_root}/{table.name}/{run_id}"
    with tempfile.TemporaryDirectory(prefix="offlake_") as tmp:
        local = Path(tmp) / FILE_NAME
        pq.write_table(rows, local, compression="snappy")
        hdfs.upload(local, f"{folder}/{FILE_NAME}")
    return target.lake_fs + folder
