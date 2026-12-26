"""The star build from start to end, with stand-ins for HDFS and Hive."""

import dataclasses
from datetime import datetime, timedelta, timezone

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from lake_fakes import FakeClient, LocalHdfs
from star_data import FINAL, publish_raw, raw_tables, rows

from offlake import star_build
from offlake.config import Config
from offlake.hdfs import HdfsError
from offlake.metastore import Metastore
from offlake.star_build import BuildError, build, check, transform
from offlake.star_tables import STAR_TABLES

CONFIG = Config.from_env({})
STAR = CONFIG.for_star()
RAW_1, RAW_2 = "run_20261226T100000000000Z", "run_20261226T110000000000Z"
NAMES = [t.name for t in STAR_TABLES]


class Lake:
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


@pytest.fixture
def lake(tmp_path):
    return Lake(tmp_path)


def without_action_9():
    data = rows()
    data["off_ball_action"] = data["off_ball_action"][:-1]
    data["off_ball_action_zone"] = [z for z in data["off_ball_action_zone"] if z[0] != 9]
    return data


def test_a_build_publishes_what_the_queries_return(lake):
    raw_files = lake.files(CONFIG.lake_root)
    built = lake.build()
    expected = transform(raw_tables())
    seen = lake.seen()
    assert all(seen[name].equals(expected[name]) for name in NAMES)
    assert built.rows == {name: expected[name].num_rows for name in NAMES}
    assert built.rows["fact_off_ball_action"] == 9 and built.rows["bridge_action_zone"] == 15
    assert lake.files(CONFIG.lake_root) == raw_files, "raw files were touched"


def test_the_hive_tables(lake):
    built = lake.build()
    assert lake.client.databases["star_tracking"].locationUri == (
        "hdfs://namenode:8020/lake/star/tracking")
    for table in STAR_TABLES:
        published = lake.star.published(table.name)
        assert published.columns == tuple((n, k.hive) for n, k in table.columns)
        assert published.properties["offlake.run_id"] == built.run_id
        assert published.properties["offlake.raw_run_id"] == built.raw_run_id == RAW_1
        assert published.properties["offlake.row_count"] == str(built.rows[table.name])


def test_the_fact_table_switches_last(lake):
    lake.build()
    lake.client.calls.clear()
    lake.build()
    assert [c for c in lake.client.calls if c.startswith("alter_table")] == [
        f"alter_table {name}" for name in NAMES]
    assert NAMES[-1] == "fact_off_ball_action"


def test_the_log_counts_what_could_surprise(lake):
    lake.build()
    assert "4 action(s) with an unknown starting third" in lake.log[-1]
    assert "1 by a player missing from the squad" in lake.log[-1]


def test_the_next_build_replaces_the_last_one(lake):
    first = lake.build()
    lake.load(without_action_9(), RAW_2)
    second = lake.build()
    assert second.raw_run_id == RAW_2
    assert lake.seen()["fact_off_ball_action"].num_rows == 8
    stored = [str(p) for p in lake.files(STAR.lake_root)]
    assert len(stored) == len(NAMES)
    assert all(second.run_id in p for p in stored) and first.run_id != second.run_id


def test_only_the_current_capture_is_opened(lake):
    old = lake.hdfs.path(f"{CONFIG.lake_root}/frame/part_capture_id=10/{RAW_1}/part-00000.parquet")
    old.write_bytes(b"not a parquet file")
    lake.build()


def test_raw_tables_of_two_loads_are_refused(lake):
    lake.raw_client.tables["player"].parameters["offlake.run_id"] = RAW_2
    with pytest.raises(BuildError, match="come from different loads"):
        lake.build()
    assert not lake.client.calls and not lake.files(STAR.lake_root)


def test_a_missing_raw_table_is_named(lake):
    del lake.raw_client.tables["capture"]
    with pytest.raises(BuildError, match="has no table capture: run `make lake-load`"):
        lake.build()


def test_missing_raw_rows_are_noticed(lake):
    lake.raw_client.tables["off_ball_action"].parameters["offlake.row_count"] = "10"
    with pytest.raises(BuildError, match="off_ball_action: read 9 rows, but 10 were loaded"):
        lake.build()


def test_a_raw_file_that_disappears_is_an_expected_error(lake, monkeypatch):
    def gone(path):
        raise FileNotFoundError(path)
    monkeypatch.setattr(lake.hdfs, "open", gone)
    with pytest.raises(BuildError, match="a raw file is gone"):
        lake.build()


def test_a_raw_column_of_another_type_is_refused(lake):
    [folder] = lake.raw.locations("player")
    file = lake.hdfs.path(folder.removeprefix(CONFIG.lake_fs)) / "part-00000.parquet"
    pq.write_table(pq.read_table(file).cast(pa.schema(
        [("player_id", pa.int32())] + [(n, pa.string()) for n in (
            "display_name", "hudl_player_id", "sfsf_person_id_external")]
        + [("created_at", pa.int64())])), file)
    with pytest.raises(BuildError, match="other columns or types"):
        lake.build()


@pytest.mark.parametrize("frame", [1010, 2005, 99999], ids=["old capture", "other match", "none"])
def test_an_action_on_the_wrong_frames_stops_the_build(lake, frame):
    data = rows()
    first = data["off_ball_action"][0]
    data["off_ball_action"][0] = (*first[:4], frame, frame, *first[6:])
    lake.load(data)
    with pytest.raises(BuildError, match="1 action.s. use frames outside .* such as action 1"):
        lake.build()
    assert not lake.client.calls


def test_a_zone_entered_in_an_old_capture_stops_the_build(lake):
    data = rows()
    data["off_ball_action_zone"][0] = (1, FINAL, 1030)
    lake.load(data)
    with pytest.raises(BuildError, match="such as action 1"):
        lake.build()


def test_a_lake_without_actions_can_be_built(lake):
    lake.load(rows() | {"off_ball_action": [], "off_ball_action_zone": []}, RAW_2)
    assert lake.build().rows["fact_off_ball_action"] == 0


@pytest.mark.parametrize("uploads", [0, 3, 6])
def test_a_build_that_fails_while_writing_changes_nothing(lake, uploads):
    first = lake.build()
    before = lake.seen()
    lake.load(without_action_9(), RAW_2)
    lake.hdfs.fail_after = lake.hdfs.uploads + uploads
    with pytest.raises(HdfsError):
        lake.build()
    assert all(lake.seen()[n].equals(before[n]) for n in NAMES)
    lake.hdfs.fail_after = None
    last = lake.build()
    assert all(last.run_id in str(p) for p in lake.files(STAR.lake_root)), "left-over files"
    assert last.run_id != first.run_id


def test_a_build_that_fails_while_publishing_leaves_readable_tables(lake):
    lake.build()
    lake.load(without_action_9(), RAW_2)
    lake.client.fail_on = "alter_table fact_off_ball_action"
    with pytest.raises(ConnectionError):
        lake.build()
    assert lake.seen()["fact_off_ball_action"].num_rows == 9
    lake.client.fail_on = None
    lake.build()
    assert lake.seen()["fact_off_ball_action"].num_rows == 8


def during_the_build(monkeypatch, action):
    """Run ``action`` between reading the raw tables and publishing."""
    real = star_build.check
    monkeypatch.setattr(star_build, "check", lambda *args: (action(), real(*args))[1])


def test_a_load_during_the_build_stops_it(lake, monkeypatch):
    lake.build()
    during_the_build(monkeypatch, lambda: lake.load(without_action_9(), RAW_2))
    with pytest.raises(BuildError, match="loaded again during the build"):
        lake.build()
    assert lake.seen()["fact_off_ball_action"].num_rows == 9


def test_new_files_deleted_by_another_build_stop_it(lake, monkeypatch):
    lake.build()
    upload = lake.hdfs.upload

    def upload_and_lose(local, path):
        upload(local, path)
        if "/dim_player/" in path:
            lake.hdfs.path(path).unlink()
    monkeypatch.setattr(lake.hdfs, "upload", upload_and_lose)
    with pytest.raises(BuildError, match="new files of dim_player are gone"):
        lake.build()
    assert lake.seen()["dim_player"].num_rows == 3


@pytest.mark.parametrize("damage, message", [
    (lambda t: t.slice(1), "does not have exactly the rows of off_ball_action"),
    (lambda t: pa.concat_tables([t, t.slice(0, 1)]), "duplicate keys"),
    (lambda t: t.set_column(4, "primary_zone_id", pa.array([99] * len(t), pa.int16())),
     "primary_zone_id has 1 value.s. that are not in dim_pitch_zone, such as 99"),
    (lambda t: t.set_column(5, "date_key", pa.nulls(len(t), pa.int32())),
     "date_key has 1 value.s. that are not in dim_date, such as None"),
], ids=["lost", "duplicated", "unknown key", "empty key"])
def test_a_wrong_fact_table_is_never_published(lake, monkeypatch, damage, message):
    def wrong(raw):
        star = transform(raw)
        return star | {"fact_off_ball_action": damage(star["fact_off_ball_action"])}
    monkeypatch.setattr(star_build, "transform", wrong)
    with pytest.raises(BuildError, match=message):
        lake.build()
    assert not lake.client.calls and not lake.files(STAR.lake_root)


def test_a_lost_bridge_row_is_noticed():
    raw = raw_tables()
    star = transform(raw)
    assert check(raw, star) == []
    star["bridge_action_zone"] = star["bridge_action_zone"].slice(1)
    assert check(raw, star) == [
        "bridge_action_zone does not have exactly the rows of off_ball_action_zone"]


def test_the_build_writes_with_the_star_folder_only(monkeypatch):
    seen = []

    class Recorder:
        def __init__(self, config):
            seen.append(config.lake_root)
            raise HdfsError("far enough")
    monkeypatch.setattr(star_build, "Hdfs", Recorder)
    with pytest.raises(HdfsError):
        star_build.run_star_build(dataclasses.replace(CONFIG, star_root="/lake_test/star"))
    assert seen == ["/lake_test/star"]
