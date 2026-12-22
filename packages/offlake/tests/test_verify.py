"""Verify finds every kind of difference between the lake and the source."""

import shutil

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from lake_fakes import FakeClient, FakeSource, LocalHdfs

from offlake.config import Config
from offlake.load import full_load
from offlake.metastore import Metastore
from offlake.tables import TABLES
from offlake.verify import compare_rows, verify

CONFIG = Config.from_env({"ETL_BATCH_ROWS": "2"})


def _batches(*sizes, text="u", start=0):
    for size in sizes:
        ids = list(range(start, start + size))
        start += size
        yield pa.record_batch({"id": pa.array(ids, pa.int64()),
                               "code": pa.array([f"{text}{i}" for i in ids], pa.string())})


@pytest.mark.parametrize("ours, theirs", [((5, 5), (3, 3, 4)), ((10,), (1,) * 10), ((0, 4), (4, 0)), ((), ())])
def test_equal_rows_may_come_in_different_batches(ours, theirs):
    assert compare_rows(_batches(*ours), _batches(*theirs), ("id",)) == (sum(ours), None)


def test_a_changed_value_is_named():
    lake = [*_batches(3), *_batches(3, text="x", start=3)]
    assert compare_rows(_batches(6), iter(lake), ("id",)) == (
        3, "row id=3: code is u3 in Postgres, x3 in the lake")


def test_extra_rows_are_named_on_either_side():
    assert compare_rows(_batches(4), _batches(3), ("id",)) == (3, "row id=3 is only in Postgres")
    assert compare_rows(_batches(3), _batches(2, 2), ("id",)) == (3, "row id=3 is only in the lake")


class Lake:
    def __init__(self, base):
        self.source, self.hdfs, self.client = FakeSource(), LocalHdfs(base), FakeClient()
        self.metastore = Metastore(self.client, CONFIG.hive_database)
        full_load(self.source, self.hdfs, self.metastore, CONFIG, log=lambda _: None)
        self.log = []

    def verify(self):
        return verify(self.source, self.hdfs, self.metastore, CONFIG, self.log.append)

    def folder(self, table, value=None):
        location = self.metastore.published(table).folders[value]
        return self.hdfs.path(location.removeprefix(CONFIG.lake_fs))


@pytest.fixture
def lake(tmp_path):
    return Lake(tmp_path)


def test_a_fresh_load_has_no_differences(lake):
    assert lake.verify() == []
    assert sum("same" in line for line in lake.log) == len(TABLES)
    assert lake.log[-1] == "the lake equals the source"


def test_a_change_in_the_source_is_found_with_the_time_of_the_load(lake):
    lake.source.rows["match"][None].append(9)
    assert lake.verify() == ["match: row match_id=9 is only in Postgres"]
    assert "2026-12-22T10:00:00" in lake.log[-1] and "load again" in lake.log[-1]


def test_every_table_is_checked_even_after_a_difference(lake):
    lake.source.text = "changed"
    found = lake.verify()
    assert {p.split(":")[0] for p in found} == {t.name for t in TABLES}


def test_a_new_and_a_vanished_partition_are_found(lake):
    lake.source.rows["frame"] = {7: [1, 2], 9: [5]}
    assert lake.verify() == ["frame: part_capture_id=8: row frame_id=3 is only in the lake",
                             "frame: part_capture_id=9: row frame_id=5 is only in Postgres"]


def test_an_empty_partition_in_the_source_is_not_a_difference(lake):
    lake.source.rows["frame"][99] = []
    assert lake.verify() == []


def test_a_missing_hive_table_is_found(lake):
    del lake.client.tables["player"]
    assert lake.verify() == ["player: there is no such Hive table"]


def test_a_wrong_hive_type_is_found(lake):
    lake.client.tables["player"].sd.cols[0].type = "int"
    problem, = lake.verify()
    assert "Hive columns" in problem and "('player_id', 'int')" in problem


def test_a_missing_file_is_found(lake):
    shutil.rmtree(lake.folder("frame", 7))
    assert lake.verify() == ["frame: part_capture_id=7: row frame_id=1 is only in Postgres"]


def test_a_second_file_in_the_folder_is_read_as_hive_would(lake):
    folder = lake.folder("match")
    shutil.copy(folder / "part-00000.parquet", folder / "part-00001.parquet")
    assert lake.verify() == ["match: row match_id=1 is only in the lake"]
    (folder / "part-00001.parquet").rename(folder / "_hidden")
    assert lake.verify() == []


def test_a_file_with_another_type_is_found(lake):
    file = lake.folder("match") / "part-00000.parquet"
    table = pq.read_table(file)
    pq.write_table(table.set_column(0, "match_id", table["match_id"].cast(pa.int32())), file)
    problem, = lake.verify()
    assert "other columns or types" in problem
