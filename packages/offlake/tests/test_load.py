"""The full load from start to end, with stand-ins for all three services."""

import pyarrow.parquet as pq
import pytest
from lake_fakes import FakeClient, FakeSource, LocalHdfs

from offlake.config import Config
from offlake.hdfs import HdfsError
from offlake.load import LoadError, full_load
from offlake.metastore import Metastore
from offlake.tables import TABLES

CONFIG = Config.from_env({})
RUN_1 = "run_20261222T100000123456Z"
RUN_2 = "run_20261222T100100123456Z"


class Lake:
    def __init__(self, base):
        self.source, self.hdfs, self.client = FakeSource(), LocalHdfs(base), FakeClient()
        self.metastore = Metastore(self.client, CONFIG.hive_database)

    def load(self):
        return full_load(self.source, self.hdfs, self.metastore, CONFIG, log=lambda _: None)

    def folder(self, path):
        return self.hdfs.path(f"{CONFIG.lake_root}/{path}")

    def ids(self, table):
        """What a reader sees: the rows in the files that the Hive table points at."""
        found = []
        for location in sorted(self.metastore.locations(table)):
            files = list(self.hdfs.path(location.removeprefix(CONFIG.lake_fs)).iterdir())
            assert files, f"{location} is empty"
            found += [i for f in files for i in pq.read_table(f).column(0).to_pylist()]
        return sorted(found)

    def everything(self):
        return {t.name: self.ids(t.name) for t in TABLES}


@pytest.fixture
def lake(tmp_path):
    return Lake(tmp_path)


def test_a_first_load_fills_every_table(lake):
    result = lake.load()
    assert result.run_id == RUN_1
    assert result.rows == {t.name: 3 for t in TABLES}
    assert lake.everything() == {t.name: [1, 2, 3] for t in TABLES}
    assert lake.folder(f"match/{RUN_1}/part-00000.parquet").is_file()
    assert lake.folder(f"frame/part_capture_id=7/{RUN_1}/part-00000.parquet").is_file()
    assert lake.folder(f"off_ball_action/part_match_id=8/{RUN_1}/part-00000.parquet").is_file()


def test_the_next_load_can_read_what_the_last_one_was(lake):
    lake.load()
    properties = lake.client.tables["frame"].parameters
    assert properties["offlake.snapshot_at"] == "2026-12-22T10:00:00.123456+00:00"
    assert properties["offlake.source_db_oid"] == "4242"
    assert properties["offlake.row_count"] == "3"


def test_files_hold_only_source_columns_one_row_group_per_batch(lake):
    lake.load()
    file = pq.ParquetFile(lake.folder(f"frame/part_capture_id=7/{RUN_1}/part-00000.parquet"))
    assert file.schema_arrow.names == ["frame_id", "code"]
    whole = pq.ParquetFile(lake.folder(f"match/{RUN_1}/part-00000.parquet")).metadata
    assert [whole.row_group(i).num_rows for i in range(whole.num_row_groups)] == [2, 1]


def test_a_second_load_replaces_the_first_and_removes_its_files(lake):
    lake.load()
    lake.source.later().rows["match"][None] = [2, 4]
    lake.load()
    assert lake.ids("match") == [2, 4]
    assert not list(lake.hdfs.base.rglob(RUN_1))


def test_partitions_come_and_go_with_the_source(lake):
    lake.load()
    lake.source.later().rows["frame"] = {8: [3], 9: [5]}
    lake.load()
    assert set(lake.metastore.partitions("frame")) == {8, 9}
    assert lake.ids("frame") == [3, 5]
    assert lake.hdfs.folders(f"{CONFIG.lake_root}/frame") == ["part_capture_id=8", "part_capture_id=9"]


def test_an_empty_partition_is_left_out_and_an_empty_table_is_not(lake):
    lake.source.rows["off_ball_action"] = {7: [], 8: [3]}
    lake.source.rows["capture_period"] = {None: []}
    lake.load()
    assert set(lake.metastore.partitions("off_ball_action")) == {8}
    assert lake.ids("capture_period") == []


@pytest.mark.parametrize("uploads", [0, 1, 7, 13])
def test_when_an_upload_fails_the_old_tables_stay_whole(lake, uploads):
    lake.load()
    before = lake.everything()
    for rows in lake.source.later().rows.values():
        for ids in rows.values():
            ids.append(99)
    lake.hdfs.uploads, lake.hdfs.fail_after = 0, uploads
    with pytest.raises(HdfsError):
        lake.load()
    assert lake.everything() == before

    lake.hdfs.fail_after = None
    lake.source.later()
    lake.load()
    assert 99 in lake.ids("match")
    assert not list(lake.hdfs.base.rglob(RUN_2)), "left-over files of the failed load"


@pytest.mark.parametrize("call", ["alter_table capture", "alter_partitions frame"])
def test_when_publishing_fails_every_table_still_reads_whole_files(lake, call):
    lake.load()
    lake.source.later()
    lake.client.fail_on = call
    with pytest.raises(ConnectionError):
        lake.load()
    assert lake.everything() == {t.name: [1, 2, 3] for t in TABLES}


def test_rows_lost_by_the_partition_join_stop_the_load(lake):
    lake.source.lost_in_join["player_frame_position"] = 1
    with pytest.raises(LoadError, match="3 rows written, but the source has 4"):
        lake.load()
    assert lake.client.tables == {}


def test_only_load_folders_are_ever_deleted(lake):
    for path in ("match/notes", "match/run_old", "frame/part_capture_id=7/keep", "frame/other"):
        lake.folder(path).mkdir(parents=True)
    lake.load()
    lake.source.later()
    lake.load()
    for path in ("match/notes", "match/run_old", "frame/part_capture_id=7/keep", "frame/other"):
        assert lake.folder(path).is_dir(), path
