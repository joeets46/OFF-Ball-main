"""Read the star schema back through Hive and compare it with the raw lake tables.

The build has checks of its own, but they use the same tables in memory as its
SQL. This starts from the files that a reader of Hive gets, and works out every
value again in Python and Arrow, without DuckDB and without code from
``star_build``. So one mistake cannot hide in both. It writes nothing.
"""

from __future__ import annotations

import calendar
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

import pyarrow as pa
import pyarrow.compute as pc

from .config import Config
from .hdfs import Hdfs
from .metastore import Metastore, Published, open_metastore
from .star_tables import RAW_COLUMNS, STAR_TABLES, UNKNOWN_ZONE, raw_schema
from .verify import WrongFile, compare_rows, lake_rows

_FACT, _BRIDGE, _ACTION = "fact_off_ball_action", "bridge_action_zone", "off_ball_action"
_SIDES = ("the raw tables", "the star tables")
_THIRDS = {"DEFENSIVE_THIRD", "MIDDLE_THIRD", "FINAL_THIRD"}
_MILLISECOND = Decimal("0.001")

Tables = Mapping[str, pa.Table]


def run_star_verify(config: Config, log: Callable[[str], None] = print) -> list[str]:
    """The ``offlake star-verify`` command. Returns the differences; none is good."""
    hdfs = Hdfs(config.for_star())
    hdfs.check()
    with open_metastore(config) as raw, open_metastore(config.for_star()) as star:
        return verify_star(hdfs, raw, star, config, log)


def verify_star(hdfs: Hdfs, raw: Metastore, star: Metastore, config: Config,
                log: Callable[[str], None] = print) -> list[str]:
    log(f"comparing Hive database {config.star_database} with {config.hive_database}")
    problems: list[str] = []

    def report(what: str, detail: str, found: list[str]) -> None:
        log(f"  {'DIFFERENT' if found else 'ok':<9} {what:<22} {'' if found else detail}".rstrip())
        for problem in found:
            log(f"            {problem}")
            problems.append(f"{what}: {problem}")

    in_raw = {name: raw.published(name) for name in RAW_COLUMNS}
    in_star = {table.name: star.published(table.name) for table in STAR_TABLES}
    for database, tables, command in ((config.hive_database, in_raw, "lake-load"),
                                      (config.star_database, in_star, "star-build")):
        if missing := [name for name, table in tables.items() if table is None]:
            report("tables", "", [f"{database} has no table {', '.join(missing)}: "
                                  f"run `make {command}` first"])
    if problems:
        return problems

    raw_runs = _property(in_raw, "offlake.run_id")
    star_runs = _property(in_star, "offlake.run_id")
    built_from = _property(in_star, "offlake.raw_run_id")
    report("one version", f"build {', '.join(star_runs)}", [
        f"the tables of {database} come from different runs ({', '.join(runs)}): "
        f"wait for `make {command}` to end, or run it again"
        for database, runs, command in ((config.hive_database, raw_runs, "lake-load"),
                                        (config.star_database, star_runs, "star-build"))
        if len(runs) != 1])

    try:
        raw_tables = _read_raw(hdfs, in_raw, config)
        star_tables = {t.name: _read(hdfs, in_star[t.name].folders.values(), t.arrow_schema, config)
                       for t in STAR_TABLES}
    except WrongFile as exc:
        report("files", "", [str(exc)])
        return problems
    except FileNotFoundError as exc:
        report("files", "", [f"a file is gone ({exc}): is a load or a build running?"])
        return problems

    # The frames are read only in part, so their number cannot be compared.
    read = {name: (raw_tables[name], in_raw[name]) for name in RAW_COLUMNS if name != "frame"}
    read |= {name: (star_tables[name], in_star[name]) for name in in_star}
    report("files", f"{len(read)} tables read completely", [
        f"{name}: read {table.num_rows:,} rows, but {int(written):,} were written"
        for name, (table, published) in read.items()
        if int(written := published.properties.get("offlake.row_count", "-1")) != table.num_rows])

    actions = raw_tables[_ACTION].num_rows
    report("actions", f"{actions:,} in {config.hive_database}, each exactly once",
           _action_problems(raw_tables, star_tables))
    report("keys", f"{sum(len(t.references) for t in STAR_TABLES)} columns, every value is in "
           "its table", _key_problems(star_tables))
    confidence = pc.sum(raw_tables[_ACTION]["detection_confidence"]).as_py() or 0
    report("totals", "per match, type, player and method; with frames; "
           f"confidence {confidence:,}", _total_problems(raw_tables, star_tables))
    report("frames", "all in the current primary capture of the match",
           _frame_problems(raw_tables))

    expected = _expected(raw_tables)
    for table in STAR_TABLES:
        found = []
        columns = tuple((name, kind.hive) for name, kind in table.columns)
        if in_star[table.name].columns != columns:
            wrong = sorted(set(in_star[table.name].columns) ^ set(columns)) or "another order"
            found.append(f"the Hive columns are not the expected ones: {wrong}")
        order = [(column, "ascending") for column in table.key]
        rows, problem = compare_rows(
            iter(expected[table.name].sort_by(order).to_batches()),
            iter(star_tables[table.name].sort_by(order).to_batches()), table.key, _SIDES)
        report(table.name, f"{rows:>12,} rows compared", found + ([problem] if problem else []))

    if built_from != raw_runs:
        log(f"note: built from raw load {', '.join(built_from)}, but {config.hive_database} now "
            f"holds {', '.join(raw_runs)}. Run `make star-build` to use it.")
    log(f"{len(problems)} difference(s)" if problems else "the star schema equals the raw tables")
    return problems


# -- read -------------------------------------------------------------------

def _property(tables: Mapping[str, Published], name: str) -> list[str]:
    return sorted({table.properties.get(name, "unknown") for table in tables.values()})


def _read(hdfs: Hdfs, folders: Iterable[str], schema: pa.Schema, config: Config,
          other_columns: bool = False, frames: pa.Array | None = None) -> pa.Table:
    """All rows of the folders, or only those of the given ``frames``."""
    return pa.Table.from_batches(
        (batch if frames is None else batch.filter(pc.is_in(batch["frame_id"], frames))
         for folder in folders for batch in lake_rows(hdfs, folder, schema, config, other_columns)),
        schema)


def _read_raw(hdfs: Hdfs, published: Mapping[str, Published], config: Config) -> Tables:
    tables = {name: _read(hdfs, published[name].folders.values(), raw_schema(name), config, True)
              for name in RAW_COLUMNS if name != "frame"}
    # There are far more frames than actions: keep only the ones in use, and
    # only of current primary captures. ``_frame_problems`` reports the others.
    used = pa.array(sorted({frame for _, frame in _used_frames(tables)}), pa.int64())
    current = {c["capture_id"] for c in tables["capture"].to_pylist()
               if c["is_current"] and c["is_primary"]}
    folders = [folder for capture, folder in published["frame"].folders.items()
               if capture in current]
    return tables | {"frame": _read(hdfs, folders, raw_schema("frame"), config, True, used)}


def _used_frames(raw: Tables) -> list[tuple[int, int]]:
    """Every action with each frame it points at."""
    return [(row["off_ball_action_id"], row[column])
            for name, columns in ((_ACTION, ("start_frame_id", "end_frame_id")),
                                  ("off_ball_action_zone", ("entered_frame_id",)))
            for row in raw[name].to_pylist() for column in columns if row[column] is not None]


# -- checks -----------------------------------------------------------------

def _action_problems(raw: Tables, star: Tables) -> list[str]:
    """No action is lost, invented or duplicated."""
    ours, theirs = (Counter(t["off_ball_action_id"].to_pylist()) for t in (raw[_ACTION], star[_FACT]))
    return [f"{len(ids)} action(s) {what}, such as {min(ids, key=str)}" for what, ids in (
        ("lost", ours.keys() - theirs.keys()),
        ("not in the raw tables", theirs.keys() - ours.keys()),
        ("more than once in the fact table", {i for i, n in theirs.items() if n > 1}),
    ) if ids]


def _key_problems(star: Tables) -> list[str]:
    """Every key is filled, and is in the table that it points at."""
    problems = []
    for table in STAR_TABLES:
        for column, target in table.references:
            [key] = next(t.key for t in STAR_TABLES if t.name == target)
            values = star[table.name][column]
            lost = values.filter(pc.invert(pc.is_in(
                values, value_set=star[target][key].combine_chunks().drop_null())))
            if len(lost):
                problems.append(f"{table.name}.{column}: {len(lost)} row(s) with a value that is "
                                f"not in {target}, such as {lost[0].as_py()}")
    return problems


def _total_problems(raw: Tables, star: Tables) -> list[str]:
    """What a report would add up is the same on both sides."""
    ours, theirs, problems = raw[_ACTION], star[_FACT], []
    for column in ("match_id", "off_ball_action_type_id", "player_id", "detection_method"):
        a, b = Counter(ours[column].to_pylist()), Counter(theirs[column].to_pylist())
        if wrong := sorted((v for v in a | b if a[v] != b[v]), key=str):
            problems.append(f"actions with {column} {wrong[0]}: {a[wrong[0]]:,} in {_SIDES[0]}, "
                            f"{b[wrong[0]]:,} in {_SIDES[1]}")
    for what, a, b in (
            ("sum of detection_confidence",
             *(pc.sum(t["detection_confidence"]).as_py() or 0 for t in (ours, theirs))),
            ("actions with frames",
             pc.count(ours["start_frame_id"]).as_py(), pc.count(theirs["period"]).as_py())):
        if a != b:
            problems.append(f"{what}: {a:,} in {_SIDES[0]}, {b:,} in {_SIDES[1]}")
    return problems


def _frame_problems(raw: Tables) -> list[str]:
    """An action may only use frames of its own match, as last delivered."""
    match_of_capture = {c["capture_id"]: c["match_id"] for c in raw["capture"].to_pylist()}
    match_of_frame = {f["frame_id"]: match_of_capture[f["capture_id"]]
                      for f in raw["frame"].to_pylist()}
    match_of_action = {a["off_ball_action_id"]: a["match_id"] for a in raw[_ACTION].to_pylist()}
    wrong = {action for action, frame in _used_frames(raw)
             if frame not in match_of_frame
             or match_of_frame[frame] != match_of_action.get(action)}
    return [f"{len(wrong)} action(s) use other frames, such as action {min(wrong)}"] if wrong else []


# -- what the star tables should hold -----------------------------------------

def _expected(raw: Tables) -> Tables:
    actions = _fact_rows(raw)
    primary = {(a["off_ball_action_id"], a["primary_zone_id"]) for a in actions}
    rows = {
        "dim_date": _calendar({m["kickoff_at"].year for m in raw["match"].to_pylist()}),
        "dim_match": raw["match"].to_pylist(),
        "dim_player": raw["player"].to_pylist(),
        "dim_action_type": raw["off_ball_action_type"].to_pylist(),
        "dim_pitch_zone": [
            *(z | {"is_third": z["zone_code"] in _THIRDS} for z in raw["pitch_zone"].to_pylist()),
            {"pitch_zone_id": UNKNOWN_ZONE, "zone_code": "UNKNOWN", "name": "Unknown",
             "is_third": False}],
        _BRIDGE: [z | {"is_primary": (z["off_ball_action_id"], z["pitch_zone_id"]) in primary}
                  for z in raw["off_ball_action_zone"].to_pylist()],
        _FACT: actions,
    }
    return {t.name: pa.Table.from_pylist(rows[t.name], t.arrow_schema) for t in STAR_TABLES}


def _calendar(years: set[int]) -> list[dict]:
    if not years:
        return []
    first, last = date(min(years), 1, 1), date(max(years), 12, 31)
    days = (first + timedelta(days=n) for n in range((last - first).days + 1))
    return [{"date_key": _date_key(day), "full_date": day, "year": day.year,
             "quarter": (day.month + 2) // 3, "month": day.month,
             "month_name": calendar.month_name[day.month], "day": day.day,
             "weekday": day.isoweekday(), "weekday_name": calendar.day_name[day.weekday()],
             "is_weekend": day.isoweekday() in (6, 7)} for day in days]


def _date_key(day: date) -> int:
    return day.year * 10_000 + day.month * 100 + day.day


def _fact_rows(raw: Tables) -> list[dict]:
    matches = {m["match_id"]: m for m in raw["match"].to_pylist()}
    squads = {(s["match_id"], s["player_id"]): s for s in raw["match_squad"].to_pylist()}
    frames = {f["frame_id"]: f for f in raw["frame"].to_pylist()}
    speed = {c["capture_id"]: c["frames_per_second"] for c in raw["capture"].to_pylist()}
    thirds = _thirds_entered(raw, frames)
    rows = []
    for action in raw[_ACTION].to_pylist():
        match = matches.get(action["match_id"], {})
        squad = squads.get((action["match_id"], action["player_id"]), {})
        start, end = frames.get(action["start_frame_id"]), frames.get(action["end_frame_id"])
        # from_pylist takes the columns of the fact table and leaves the others.
        rows.append(action | squad | {
            "primary_zone_id": _starting_third(thirds.get(action["off_ball_action_id"], [])),
            "date_key": _date_key(match["kickoff_at"]) if match else None,
            "team_name": match.get({"H": "home_team_name", "A": "away_team_name"}.get(
                squad.get("team_side"))),
            "period": start and start["period"],
            "start_clock_ms": start and start["period_clock_ms"],
            "duration_s": start and end and (
                Decimal(end["frame_number"] - start["frame_number"]) / speed[start["capture_id"]]
            ).quantize(_MILLISECOND, ROUND_HALF_UP)})
    return rows


def _thirds_entered(raw: Tables, frames: Mapping[int, dict]) -> dict[int, list[tuple]]:
    """For each action, the thirds it touched, each with the frame number or None."""
    ids = {z["pitch_zone_id"] for z in raw["pitch_zone"].to_pylist() if z["zone_code"] in _THIRDS}
    entered: dict[int, list[tuple]] = {}
    for zone in raw["off_ball_action_zone"].to_pylist():
        if zone["pitch_zone_id"] in ids:
            frame = frames.get(zone["entered_frame_id"])
            entered.setdefault(zone["off_ball_action_id"], []).append(
                (frame and frame["frame_number"], zone["pitch_zone_id"]))
    return entered


def _starting_third(entered: list[tuple[int | None, int]]) -> int:
    if len(entered) == 1:
        return entered[0][1]
    if not entered or any(number is None for number, _ in entered):
        return UNKNOWN_ZONE
    return min(entered)[1]  # the first frame, and then the lowest zone id
