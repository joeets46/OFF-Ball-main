"""A small raw lake, written by hand, with every case that the star schema must handle.

Match 1 was delivered twice: capture 10 is old, 11 is current. The frames of
capture 11 are 1100 to 1199, numbered 0 to 99, at 25 a second. Match 2 has
capture 20 with frames 2000 to 2009, at 10 a second.
"""

from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
from lake_fakes import FakeClient, LocalHdfs

from offlake.config import Config
from offlake.metastore import Files, Metastore, TableVersion
from offlake.star_build import build
from offlake.star_tables import RAW_COLUMNS, STAR_TABLES, raw_schema

DEFENSIVE, MIDDLE, FINAL, BOX, RIGHT, LEFT = 1, 2, 3, 4, 5, 6
RUN, PRESS = 1, 4

CONFIG = Config.from_env({})
STAR = CONFIG.for_star()
RAW_1, RAW_2 = "run_20261226T100000000000Z", "run_20261226T110000000000Z"
NAMES = [t.name for t in STAR_TABLES]


def _utc(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=timezone.utc)


def _model(action, match, player, kind, start, end, confidence="0.900", shot=None):
    return (action, match, player, kind, start, end, shot, "model", "v1", Decimal(confidence))


def _analyst(action, match, player, kind):
    return (action, match, player, kind, None, None, None, "analyst", None, None)


def rows() -> dict[str, list[tuple]]:
    """New lists each time, so a test may change them."""
    size = (Decimal("105.00"), Decimal("68.00"))
    return {
        "match": [
            (1, "game-1", "EV1", _utc(2026, 2, 7, 15), "Reds", "Blues", *size),
            # Already 1 January in most of the world, but not in UTC.
            (2, None, None, _utc(2026, 12, 31, 23, 30), "Blues", "Reds", *size),
        ],
        "player": [(7, "Ana", "hudl-7", "P7"), (8, "Bo", None, None), (9, "Cy", None, None)],
        # Player 7 wears another shirt, and plays away, in match 2.
        "match_squad": [(1, 7, "H", 10, True, False), (1, 8, "A", 1, True, True),
                        (2, 7, "A", 20, False, False)],
        "off_ball_action_type": [(RUN, "RUN_IN_BEHIND", "Run in behind", "in_possession"),
                                 (PRESS, "PRESS", "Press", "out_of_possession")],
        "pitch_zone": [(i, code, code.title(), *map(Decimal, edges)) for i, code, edges in (
            (DEFENSIVE, "DEFENSIVE_THIRD", ("0.00", "33.33", "0.00", "100.00")),
            (MIDDLE, "MIDDLE_THIRD", ("33.33", "66.67", "0.00", "100.00")),
            (FINAL, "FINAL_THIRD", ("66.67", "100.00", "0.00", "100.00")),
            (BOX, "PENALTY_BOX", ("84.29", "100.00", "20.35", "79.65")),
            (RIGHT, "RIGHT_HALF_SPACE", ("0.00", "100.00", "20.35", "36.53")),
            (LEFT, "LEFT_HALF_SPACE", ("0.00", "100.00", "63.47", "79.65")))],
        "capture": [(10, 1, False, True, 25), (11, 1, True, True, 25), (20, 2, True, True, 10)],
        "frame": [(100 * c + n, c, n, 1 if n < 50 else 2, (n % 50) * 40)
                  for c in (10, 11) for n in range(100)]
                 + [(2000 + n, 20, n, 1, n * 100) for n in range(10)],
        "off_ball_action": [
            _model(1, 1, 7, RUN, 1110, 1160, "0.875", shot="shot-1"),
            _model(2, 1, 8, PRESS, 1150, 1151),
            _analyst(3, 1, 7, RUN),
            _analyst(4, 1, 7, RUN),
            _model(5, 1, 7, RUN, 1120, 1130),
            _model(6, 1, 7, RUN, 1120, 1130),
            _model(7, 2, 7, RUN, 2000, 2003),
            _model(8, 1, 9, RUN, 1120, 1130),
            _analyst(9, 1, 7, RUN),
        ],
        "off_ball_action_zone": [
            # 1: from the middle into the final third. The box came last.
            (1, FINAL, 1130), (1, MIDDLE, 1110), (1, LEFT, 1110), (1, BOX, 1140),
            # 2: one third.
            (2, DEFENSIVE, 1150),
            # 3: an analyst's, with one third. 4: with two, so the order is unknown.
            (3, FINAL, None), (3, BOX, None), (4, MIDDLE, None), (4, FINAL, None),
            # 5: no zone at all. 6: only a zone that is not a third.
            (6, RIGHT, 1120),
            # 7: on the line between two thirds in the same frame.
            (7, FINAL, 2000), (7, MIDDLE, 2000),
            (8, MIDDLE, 1120),
            # 9: only one of two thirds has a time.
            (9, MIDDLE, None), (9, DEFENSIVE, 1120),
        ],
    }


def raw_tables(data: dict[str, list[tuple]] | None = None) -> dict[str, pa.Table]:
    """The rows as Arrow tables, with the types that a load writes."""
    data = data or rows()
    return {name: pa.Table.from_pylist(
        [dict(zip(raw_schema(name).names, row, strict=True)) for row in data[name]],
        schema=raw_schema(name)) for name in RAW_COLUMNS}


def publish_raw(hdfs, metastore, config, data=None, run_id=RAW_1):
    """Put the rows in a lake the way that a load does: files, partitions, properties."""
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / "part-00000.parquet"

        def write(table: pa.Table, folder: str) -> Files:
            # A real file has more columns than the star schema reads.
            pq.write_table(table.append_column("created_at", pa.nulls(len(table), pa.int64())),
                           local)
            hdfs.upload(local, f"{folder}/{run_id}/{local.name}")
            return Files(f"{config.lake_fs}{folder}/{run_id}", table.num_rows)

        for name, table in raw_tables(data).items():
            folder = f"{config.lake_root}/{name}"
            columns = tuple((c, kind.hive) for c, kind in RAW_COLUMNS[name])
            properties = {"offlake.run_id": run_id, "offlake.row_count": str(table.num_rows)}
            split = {"frame": "capture_id", "off_ball_action": "match_id",
                     "off_ball_action_zone": "match_id"}.get(name)
            if split is None:
                metastore.publish(TableVersion(
                    name, columns, write(table, folder).location, properties))
                continue
            if split in table.column_names:
                values = table[split].to_pylist()
            else:
                match_of = {a[0]: a[1] for a in (data or rows())["off_ball_action"]}
                values = [match_of[a] for a in table["off_ball_action_id"].to_pylist()]
            column = f"part_{split}"
            files = {v: write(table.filter(pa.array([x == v for x in values])),
                              f"{folder}/{column}={v}") for v in sorted(set(values))}
            metastore.publish(TableVersion(name, columns, config.lake_fs + folder, properties,
                                           column, files))


def without_action_9():
    data = rows()
    data["off_ball_action"] = data["off_ball_action"][:-1]
    data["off_ball_action_zone"] = [z for z in data["off_ball_action_zone"] if z[0] != 9]
    return data


class Lake:
    """The raw lake above, loaded, with stand-ins for HDFS and Hive."""

    def __init__(self, base):
        self.hdfs = LocalHdfs(base)
        self.raw_client, self.client = FakeClient(), FakeClient()
        self.raw = Metastore(self.raw_client, CONFIG.hive_database)
        self.star = Metastore(self.client, STAR.hive_database)
        self.now = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)
        self.log = []
        self.load()

    def load(self, data=None, run_id=RAW_1):
        publish_raw(self.hdfs, self.raw, CONFIG, data, run_id)

    def build(self):
        self.now += timedelta(minutes=1)
        return build(self.hdfs, self.raw, self.star, CONFIG, self.log.append, self.now)

    def seen(self):
        """What a reader of Hive sees."""
        out = {}
        for name in NAMES:
            [location] = self.star.locations(name)
            [file] = self.hdfs.path(location.removeprefix(CONFIG.lake_fs)).iterdir()
            out[name] = pq.read_table(file)
        return out

    def files(self, root):
        return {p: p.stat().st_mtime_ns for p in self.hdfs.path(root).rglob("*") if p.is_file()}
